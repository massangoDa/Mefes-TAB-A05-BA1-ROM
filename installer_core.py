"""Mefes installer core logic (no GUI, no device writes by itself).

Safety rules baked in from real-device findings (2026-12-31):
- Only vbmeta / system / vendor may ever be flashed (allowlist).
- Stock vbmeta is flashed with NO options. --disable-verity /
  --disable-verification (flags=2/3) breaks androidboot.* passing on
  this device and must never be generated.
- para is never erased. The BCB lives in the first 2 KiB of para
  (/dev/block/mmcblk0p16); the MTK ENV at 0x20000 must be preserved.
  Clearing = write 2048 zero bytes at offset 0, sync, read back.
- Wipe is an explicit user choice, never a silent default.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path

SUPPORTED_MODEL = "TAB-A05-BA1"
# After Mefes is installed the model reports as Mefes vanilla;
# that is the same TAB-A05-BA1, not an unsupported device.
SUPPORTED_MODELS = (SUPPORTED_MODEL, "Mefes vanilla")
SUPPORTED_PRODUCT = "a05ba"  # fastboot `product` value for TAB-A05-BA1
ALLOWED_PARTITIONS = ("vbmeta", "system", "vendor")
PARA_DEVICE = "/dev/block/mmcblk0p16"
BCB_SIZE = 2048
ENV_OFFSET = 0x20000


# ---------------------------------------------------------------- manifest
@dataclass
class ImageEntry:
    partition: str
    file: str
    sha256: str
    size: int = 0
    # bundled: next to the installer. release: pinned GitHub Release
    # download. device: never redistributed; extracted from the
    # user's own device (vendor/vbmeta contain proprietary binaries).
    source: str = "bundled"
    url: str = ""
    # SHA-256 values an extracted device image may have before the
    # local patch step. Only an exact sha256 match may be flashed.
    accepted_extract_sha256: list[str] = field(default_factory=list)


@dataclass
class Manifest:
    name: str
    version: str
    model: str
    product: str
    images: list[ImageEntry]
    notes: str = ""
    release_repo: str = ""   # e.g. owner/Mefes-Tools
    release_tag: str = ""    # pinned tag, never "latest"
    root: dict = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "Manifest":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        images = [ImageEntry(**img) for img in data["images"]]
        for img in images:
            if img.partition not in ALLOWED_PARTITIONS:
                raise ValueError(
                    f"manifest contains forbidden partition: {img.partition!r} "
                    f"(allowed: {', '.join(ALLOWED_PARTITIONS)})"
                )
            if not re.fullmatch(r"[0-9a-fA-F]{64}", img.sha256):
                raise ValueError(f"bad sha256 for {img.partition}")
            if img.source not in ("bundled", "release", "device"):
                raise ValueError(f"bad image source for {img.partition}: {img.source!r}")
            if img.url and not img.url.startswith("https://"):
                raise ValueError(f"image {img.partition}: URL must be https")
            for digest in img.accepted_extract_sha256:
                if not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
                    raise ValueError(f"bad extract sha256 for {img.partition}")
        parts = [i.partition for i in images]
        if len(parts) != len(set(parts)):
            raise ValueError("manifest has duplicate partitions")
        if "system" not in parts:
            raise ValueError("manifest has no system image")
        return cls(
            name=data.get("name", "Mefes"),
            version=str(data.get("version", "?")),
            model=data.get("model", SUPPORTED_MODEL),
            product=data.get("product", SUPPORTED_PRODUCT),
            images=images,
            notes=data.get("notes", ""),
            release_repo=data.get("release_repo", ""),
            release_tag=data.get("release_tag", ""),
            root=data.get("root", {}) or {},
        )

    def image(self, partition: str) -> ImageEntry:
        for img in self.images:
            if img.partition == partition:
                return img
        raise KeyError(partition)


def sha256_file(path: Path, progress=None, chunk: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    total = path.stat().st_size
    done = 0
    with path.open("rb") as fh:
        while True:
            buf = fh.read(chunk)
            if not buf:
                break
            h.update(buf)
            done += len(buf)
            if progress:
                progress(done, total)
    return h.hexdigest()


@dataclass
class VerifyResult:
    partition: str
    path: Path
    ok: bool
    detail: str


def verify_package(manifest: Manifest, base_dir: Path, progress=None,
                   paths: dict | None = None) -> list[VerifyResult]:
    results = []
    for img in manifest.images:
        path = Path(paths[img.partition]).resolve() if paths and img.partition in paths \
            else (base_dir / img.file).resolve()
        if not path.is_file():
            results.append(VerifyResult(img.partition, path, False, "ファイルがありません"))
            continue
        if img.size and path.stat().st_size != img.size:
            results.append(
                VerifyResult(img.partition, path, False,
                             f"サイズ不一致: {path.stat().st_size} != {img.size}")
            )
            continue
        digest = sha256_file(
            path,
            progress=(lambda d, t, p=img.partition: progress(p, d, t)) if progress else None,
        )
        ok = digest.lower() == img.sha256.lower()
        results.append(
            VerifyResult(img.partition, path, ok,
                         "SHA-256 一致" if ok else f"SHA-256 不一致: {digest}")
        )
    return results


# ------------------------------------------------------- ROM acquisition
def image_url(manifest: Manifest, img: ImageEntry) -> str:
    """Pinned download URL for a release image ("" if not downloadable)."""
    if img.url:
        return img.url
    if img.source == "release" and manifest.release_repo and manifest.release_tag:
        return (f"https://github.com/{manifest.release_repo}/releases/"
                f"download/{manifest.release_tag}/{Path(img.file).name}")
    return ""


def default_rom_cache_dir(manifest: Manifest, platform: str = "",
                          home: Path | None = None,
                          environ: dict | None = None) -> Path:
    """Per-user cache: Mefes/rom/<version>/ (never the install folder)."""
    import os
    import sys
    platform = platform or sys.platform
    environ = os.environ if environ is None else environ
    home = Path.home() if home is None else Path(home)
    if platform.startswith("win"):
        base = Path(environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
    elif platform == "darwin":
        base = home / "Library" / "Caches"
    else:
        base = Path(environ.get("XDG_CACHE_HOME") or home / ".cache")
    return base / "Mefes" / "rom" / manifest.version


def _file_matches(path: Path, sha256: str, size: int = 0) -> bool:
    return (path.is_file()
            and (not size or path.stat().st_size == size)
            and sha256_file(path) == sha256.lower())


def download_image(manifest: Manifest, img: ImageEntry, cache_dir: Path,
                   progress=None, timeout: int = 60, retries: int = 2,
                   opener=None, sleep=None) -> Path:
    """Download a release image into cache; SHA mismatch is discarded.

    Same contract as download_app: .part file, size+SHA-256 verify,
    atomic rename. A cached file is reused only on exact hash match.
    """
    import urllib.request
    url = image_url(manifest, img)
    if not url:
        raise ValueError(f"{img.partition}: ダウンロード先がmanifestにありません")
    sleep = sleep or time.sleep
    open_url = opener or urllib.request.urlopen
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    dest = cache_dir / Path(img.file).name
    if _file_matches(dest, img.sha256, img.size):
        return dest
    tmp = dest.with_suffix(dest.suffix + ".part")
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "MefesTools/1.0"})
            done = 0
            with open_url(req, timeout=timeout) as resp, tmp.open("wb") as fh:
                total = int(resp.headers.get("Content-Length") or img.size or 0)
                while True:
                    buf = resp.read(1024 * 256)
                    if not buf:
                        break
                    fh.write(buf)
                    done += len(buf)
                    if progress:
                        progress(img.partition, done, total)
            break
        except Exception as exc:
            last_exc = exc
            tmp.unlink(missing_ok=True)
            if attempt < retries:
                sleep(2 * (attempt + 1))
    else:
        raise ValueError(
            f"{img.partition}: {retries + 1}回試しても取得できませんでした ({last_exc})")
    if img.size and tmp.stat().st_size != img.size:
        tmp.unlink(missing_ok=True)
        raise ValueError(f"{img.partition}: サイズ不一致のため破棄しました")
    digest = sha256_file(tmp)
    if digest != img.sha256.lower():
        tmp.unlink(missing_ok=True)
        raise ValueError(f"{img.partition}: SHA-256不一致のため破棄しました ({digest})")
    tmp.replace(dest)
    return dest



def apply_vendor_patch(src: Path, dest: Path, patch_path: Path) -> Path:
    """Patch an extracted vendor image to the Mefes vendor locally.

    The patch file holds only the byte runs Mefes changes (fstab/init
    crypto fixes, feature/odm removals, SELinux appends, identity);
    the proprietary vendor content comes from the user's own device
    and is never redistributed. Unknown base SHA -> refuse.
    Result must match the patch target SHA-256 or nothing is kept.
    """
    patch = json.loads(Path(patch_path).read_text(encoding="utf-8"))
    data = bytearray(Path(src).read_bytes())
    base = patch.get("bases", {}).get(hashlib.sha256(bytes(data)).hexdigest())
    if base is None or len(data) != base.get("size"):
        raise ValueError("vendor: 想定外の素イメージのためパッチを適用できません")
    for offset, encoded in base["runs"]:
        chunk = base64.b64decode(encoded)
        data[offset:offset + len(chunk)] = chunk
    if hashlib.sha256(bytes(data)).hexdigest() != patch["target_sha256"]:
        raise ValueError("vendor: パッチ後のSHA-256が一致しないため破棄しました")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    tmp.write_bytes(bytes(data))
    tmp.replace(dest)
    return dest


def extracted_image_path(img: ImageEntry, cache_dir: Path) -> Path:
    return Path(cache_dir) / "extracted" / Path(img.file).name


def resolve_image(manifest: Manifest, img: ImageEntry, base_dir: Path,
                  cache_dir: Path, fetch: bool = False,
                  progress=None) -> Path:
    """Bundled (SHA match) > cache (SHA match) > release download.

    Device-source images (vendor/vbmeta) are never downloaded: only a
    bundled copy or an exact-match extraction from the user's device
    is accepted. A known pre-patch extraction is reported as such and
    is never returned for flashing.
    """
    bundled = Path(base_dir) / img.file
    if _file_matches(bundled, img.sha256, img.size):
        return bundled
    cache_dir = Path(cache_dir)
    cached = (extracted_image_path(img, cache_dir)
              if img.source == "device" else cache_dir / Path(img.file).name)
    if _file_matches(cached, img.sha256, img.size):
        return cached
    if img.source == "device":
        patched = cache_dir / Path(img.file).name
        if _file_matches(patched, img.sha256, img.size):
            return patched
    if img.source == "release":
        if fetch:
            return download_image(manifest, img, cache_dir, progress=progress)
        raise FileNotFoundError(
            f"{img.partition}: まだ取得していません (Releaseからダウンロードします)")
    if img.source == "device":
        if cached.is_file():
            digest = sha256_file(cached)
            if digest in [d.lower() for d in img.accepted_extract_sha256]:
                patch_path = Path(base_dir) / "vendor-patch.json"
                if img.partition == "vendor" and patch_path.is_file():
                    patched = cache_dir / Path(img.file).name
                    apply_vendor_patch(cached, patched, patch_path)
                    if _file_matches(patched, img.sha256, img.size):
                        return patched
                    raise ValueError(
                        "vendor: パッチ後のSHA-256がmanifestと一致しません")
                raise ValueError(
                    f"{img.partition}: 端末から取り出した素のイメージです。"
                    "Mefes用パッチ適用が未完了のため、このままでは焼けません")
            raise ValueError(
                f"{img.partition}: 取り出したイメージのSHA-256が想定と違います ({digest})")
        raise FileNotFoundError(
            f"{img.partition}: 配布していないため、端末から取り出す必要があります")
    raise FileNotFoundError(f"{img.partition}: ファイルがありません ({bundled})")


def resolve_images(manifest: Manifest, base_dir: Path, cache_dir: Path,
                   fetch: bool = False, progress=None) -> dict[str, Path]:
    return {img.partition: resolve_image(manifest, img, base_dir, cache_dir,
                                         fetch=fetch, progress=progress)
            for img in manifest.images}


def extract_device_image(adb: str, img: ImageEntry, cache_dir: Path,
                         serial: str = "", popen=None) -> Path:
    """Extract vendor/vbmeta from the user's own device via adb.

    Read-only on the device (dd from by-name). Needs adb root
    (recovery / Magisk / userdebug); a permission failure is reported
    plainly and nothing is kept. Size must match the manifest; the
    SHA-256 is recorded by the caller. Proven route on this unit:
    Magisk temporary boot gave uid=0 and a full partition backup
    (2026-12-31); plain shell cannot read block devices.
    """
    dest = extracted_image_path(img, Path(cache_dir))
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    cmd = _adb_cmd(adb, serial, "exec-out", "dd",
                   f"if=/dev/block/by-name/{img.partition}",
                   "bs=1048576")
    popen = popen or subprocess.Popen
    proc = popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    written = 0
    with tmp.open("wb") as fh:
        while True:
            buf = proc.stdout.read(1024 * 256)
            if not buf:
                break
            fh.write(buf)
            written += len(buf)
    err = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
    rc = proc.wait()
    if rc != 0 or (img.size and written != img.size):
        tmp.unlink(missing_ok=True)
        raise ValueError(
            f"{img.partition}を取り出せませんでした (rc={rc}, {written} bytes)。"
            "adb root が使える状態 (リカバリ/Magisk) で再試行してください。"
            + (f" {err.strip()}" if err.strip() else ""))
    tmp.replace(dest)
    return dest


# ---------------------------------------------------------------- root prep
ROOT_WARNING_JA = (
    "root化するとセキュリティが下がります。root権限を渡したアプリは"
    "端末全体を操作できます。銀行・決済アプリやPlay Integrityは"
    "通らない見込みです。保証やサービスの規約に触れる可能性もあります。")


def root_ready(manifest: Manifest) -> tuple[bool, str]:
    """Root stays disabled until a pinned Magisk build is verified."""
    cfg = manifest.root or {}
    if not cfg.get("enabled"):
        return False, "root化は準備中です (既定OFF)"
    if not re.fullmatch(r"[0-9a-fA-F]{64}", str(cfg.get("sha256", ""))):
        return False, "Magiskの版固定SHA-256が未確定のため有効化できません"
    if not str(cfg.get("url", "")).startswith("https://"):
        return False, "Magiskの公式取得先が未確定です"
    return True, ""


def root_steps(manifest: Manifest) -> list["Step"]:
    """Optional, last, isolated: failure never fails the OS install.

    Design (proven on-device with Magisk v27, 2026-12-31): fetch the
    pinned Magisk APK from the official GitHub release + SHA verify,
    patch the stock boot image ON-DEVICE, flash boot only, keep the
    stock boot for unroot. No vbmeta flags, no recovery patch.
    """
    cfg = manifest.root or {}
    return [Step(
        "root化する (Magisk・任意)",
        guidance=(ROOT_WARNING_JA + " "
                  f"Magisk {cfg.get('version', '?')} を公式配布元から取得し"
                  "SHA-256を照合、端末上でbootをパッチしてbootだけ書き込みます。"
                  "解除は純正bootの再書き込みです。"),
        kind="root_patch", optional=True,
        params={"version": cfg.get("version", "")})]


# ------------------------------------------------------------------ device
@dataclass
class DeviceInfo:
    mode: str = "none"          # adb | fastboot | recovery | none | multiple
    serial: str = ""
    model: str = ""
    product: str = ""
    unlocked: bool | None = None
    detail: str = ""
    mefes_version: str = ""
    build_id: str = ""

    @property
    def model_ok(self) -> bool:
        return (self.model in SUPPORTED_MODELS
                or self.product == SUPPORTED_PRODUCT
                or bool(self.mefes_version)
                or SUPPORTED_MODEL in (self.build_id or ""))

    @property
    def support_reason(self) -> str:
        """Symbol + words for the GUI; never colour alone."""
        basis = (f"model={self.model or '-'} / "
                 f"product={self.product or '-'}")
        if self.mefes_version:
            basis += f" / Mefes {self.mefes_version}"
        if self.model_ok:
            return f"✓ 対象端末です（{basis}）"
        if self.mode in ("adb", "fastboot", "recovery"):
            return (f"? 対象か判定できません（{basis}）。"
                    f"{SUPPORTED_MODEL} / product={SUPPORTED_PRODUCT} "
                    "のどちらも確認できませんでした")
        return f"? まだ判定できません（{basis}）"


def _run(cmd: list[str], timeout: int = 15) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def find_tool(name: str, bundled_dir: Path | None = None) -> str | None:
    """Prefer a bundled platform-tools copy next to the installer."""
    if bundled_dir:
        for cand in (bundled_dir / name, bundled_dir / f"{name}.exe",
                     bundled_dir / "platform-tools" / name,
                     bundled_dir / "platform-tools" / f"{name}.exe"):
            if cand.is_file():
                return str(cand)
    return shutil.which(name)


def parse_adb_devices(text: str) -> list[tuple[str, str]]:
    out = []
    for line in (text or "").splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2:
            out.append((parts[0], parts[1]))
    return out


def parse_fastboot_devices(text: str) -> list[str]:
    return [line.split()[0] for line in (text or "").splitlines()
            if line.split()]


def parse_getvar(text: str, key: str) -> str:
    # fastboot prints "(bootloader) product: a05ba" on stderr.
    m = re.search(rf"{re.escape(key)}:\s*(\S+)", text or "")
    return m.group(1) if m else ""


def unlocked_from_props(props: dict) -> bool | None:
    """Bootloader lock state from Android properties, or None.

    ro.boot.flash.locked is the direct flag (0 = unlocked).
    vbmeta device_state / verifiedbootstate are fallbacks for
    builds that do not expose it.  Unknown stays unknown: callers
    must not treat it as locked or unlocked.
    """
    locked = (props.get("ro.boot.flash.locked") or "").strip()
    if locked == "0":
        return True
    if locked == "1":
        return False
    state = (props.get("ro.boot.vbmeta.device_state") or "").strip().lower()
    if state == "unlocked":
        return True
    if state == "locked":
        return False
    vb = (props.get("ro.boot.verifiedbootstate") or "").strip().lower()
    if vb == "orange":
        return True
    if vb in ("green", "yellow"):
        return False
    return None


def detect_device(adb: str | None, fastboot: str | None, runner=None) -> DeviceInfo:
    """Read-only detection. Never reboots or writes anything."""
    run = runner or (lambda cmd: _run(cmd))
    if fastboot:
        try:
            r = run([fastboot, "devices"])
            serials = parse_fastboot_devices((r.stdout or '') + (r.stderr or ''))
        except Exception:
            serials = []
        if len(serials) > 1:
            return DeviceInfo(mode="multiple", detail="fastboot端末が複数あります。1台だけ接続してください")
        if serials:
            info = DeviceInfo(mode="fastboot", serial=serials[0])
            try:
                r = run([fastboot, "-s", serials[0], "getvar", "product"])
                info.product = parse_getvar((r.stdout or '') + (r.stderr or ''), "product")
                r = run([fastboot, "-s", serials[0], "getvar", "unlocked"])
                val = parse_getvar((r.stdout or '') + (r.stderr or ''), "unlocked")
                info.unlocked = val.lower() in ("yes", "true", "1") if val else None
            except Exception:
                pass
            info.detail = "fastboot接続中"
            return info
    if adb:
        try:
            r = run([adb, "devices"])
            devices = parse_adb_devices(r.stdout or '')
        except Exception:
            devices = []
        usable = [(s, st) for s, st in devices if st in ("device", "recovery")]
        if len(usable) > 1:
            return DeviceInfo(mode="multiple", detail="adb端末が複数あります。1台だけ接続してください")
        if usable:
            serial, state = usable[0]
            info = DeviceInfo(mode="recovery" if state == "recovery" else "adb",
                              serial=serial)
            props = {}
            for prop, attr in (("ro.product.model", "model"),
                               ("ro.product.device", "product"),
                               ("ro.mefes.version", "mefes_version"),
                               ("ro.build.display.id", "build_id"),
                               ("ro.boot.flash.locked", None),
                               ("ro.boot.vbmeta.device_state", None),
                               ("ro.boot.verifiedbootstate", None)):
                try:
                    r = run([adb, "-s", serial, "shell", "getprop", prop])
                    value = (r.stdout or '').strip()
                except Exception:
                    value = ""
                props[prop] = value
                if attr:
                    setattr(info, attr, value)
            # Without this, an already-unlocked device in Android
            # looked "unknown" and the unlock wizard opened anyway.
            info.unlocked = unlocked_from_props(props)
            # Mefes reports a spoofed/GSI device name; model is the check.
            if info.product != SUPPORTED_PRODUCT and info.model_ok:
                info.product = SUPPORTED_PRODUCT
            info.detail = "Android起動中" if state == "device" else "リカバリ接続中"
            return info
        if devices:
            return DeviceInfo(mode="none",
                              detail="端末が見えていますが未許可です。画面でUSBデバッグを許可してください")
    return DeviceInfo(mode="none", detail="端末が見つかりません。USBケーブルを確認してください")




# ------------------------------------------------------------------ unlock
UNLOCK_WARNINGS = (
    "アンロックすると端末内のデータは全部消えます。",
    "メーカー保証とBenesseのサービス（進研ゼミ等）は受けられなくなる可能性があります。解約済みか確認してください。",
    "端末画面での確認操作（音量キーで選択、電源キーで確定）は自動化できません。",
)

def unlock_status(info: DeviceInfo) -> str:
    """already | locked | unknown | no-device"""
    if info.mode not in ("adb", "fastboot", "recovery"):
        return "no-device"
    if info.unlocked is True:
        return "already"
    if info.unlocked is False:
        return "locked"
    return "unknown"

def unlock_gate(info: DeviceInfo) -> str:
    """What pressing the unlock button may do: "already" | "open".

    "already" means stop before the wizard: no warnings page, no
    reboot, no unlock command.  Anything else may open the wizard,
    whose own polling still stops it if unlocked turns up later.
    """
    return "already" if unlock_status(info) == "already" else "open"


def build_unlock_plan(info: DeviceInfo, adb: str = "adb",
                      fastboot: str = "fastboot") -> list:
    """Steps to unlock the bootloader. Already-unlocked -> guidance only.

    Manual parts (developer options OEM unlocking, on-device confirm)
    stay guidance steps; the fastboot command itself is automated.
    Executing this plan wipes userdata: callers must confirm first.
    """
    status = unlock_status(info)
    if status == "already":
        return [Step("アンロック済みです（何もしません）", None,
                     guidance="ブートローダーは解除済みです。アンロック作業は不要です。",
                     kind="guidance")]
    # TAB-A05-BA1 stock has NO OEM-unlock toggle (SmileTabLabo wiki /
    # device-next.md): fastboot alone cannot unlock.  The proven path
    # is CVE-2022-38181 + EasyBLU on-device first (flips the frp
    # unlock-ability byte), then `fastboot flashing unlock` + Vol+.
    steps = [Step(
        "端末側の手操作: EasyBLUでアンロック可能化（純正にOEMロック解除トグルは無い）",
        None,
        guidance=("純正OSにはOEMロック解除トグルが無く、fastbootだけでは"
                  "アンロックできません。先に端末側でEasyBLU"
                  "（CVE-2022-38181利用）を実行してアンロック可能化し、"
                  "USBデバッグをONにしてください。ここは自動化できません。"
                  "PixelTouch公式手順でもこの前提です。"),
        kind="guidance")]
    serial = info.serial
    if info.mode != "fastboot":
        argv = [adb] + (["-s", serial] if serial else []) + ["reboot", "bootloader"]
        steps.append(Step("fastbootモードへ再起動", argv))
    fb = [fastboot] + (["-s", serial] if serial else [])
    steps.append(Step("対象端末か判定 (product)", fb + ["getvar", "product"],
                      kind="getvar_assert",
                      params={"key": "product", "expected": SUPPORTED_PRODUCT}))
    steps.append(Step(
        "アンロック実行（端末画面で音量+を押して確定）",
        fb + ["flashing", "unlock"], destructive=True))
    steps.append(Step("アンロック結果を判定 (unlocked: yes)",
                      fb + ["getvar", "unlocked"], kind="getvar_assert",
                      params={"key": "unlocked", "expected": "yes"}))
    return steps


# ------------------------------------------------------- unlock wizard
@dataclass
class WizardStep:
    """One screen of the unlock assist wizard.

    detect: how completion is recognised.
      "adb" / "fastboot" / "product" / "unlocked" -> auto-detected
      from a fresh read-only DeviceInfo; the GUI polls and advances
      by itself.  "manual" -> cannot be detected (EasyBLU, on-device
      keys); the GUI shows a できたら次へ button.  "done" -> last
      screen.
    action: command the GUI may send when the user presses the
    step's button (reboot to bootloader / flashing unlock).  The
    wizard itself never runs anything on its own.
    """
    id: str
    title: str
    instruction: str
    detect: str = "manual"
    action: list | None = None
    action_label: str = ""


def build_unlock_wizard(info: DeviceInfo, adb: str = "adb",
                        fastboot: str = "fastboot") -> list:
    """Step-by-step unlock assist, shaped by where the device is now.

    Stock TAB-A05-BA1 has no OEM-unlock toggle: EasyBLU on-device
    first, then fastboot flashing unlock + Vol+ confirm, then the
    device wipes itself.  Already-unlocked -> a single done screen.
    """
    if unlock_status(info) == "already":
        return [WizardStep(
            "done", "アンロック済みです",
            "ブートローダーは解除済みです。アンロック作業は不要です。",
            detect="done")]
    serial = info.serial
    fb = [fastboot] + (["-s", serial] if serial else [])
    steps: list = []
    if info.mode != "fastboot":
        steps.append(WizardStep(
            "connect", "端末をつないでください",
            "USBケーブルで端末をつなぎ、Androidを起動してください。\n"
            "USBデバッグをONにして、画面に許可が出たら許可してください。\n"
            "つながると自動で次へ進みます。",
            detect="adb"))
        steps.append(WizardStep(
            "easyblu", "端末側でEasyBLUを実行してください",
            "純正OSにはOEMロック解除トグルが無いため、先に端末側で"
            "EasyBLU（CVE-2022-38181利用）を実行して、アンロックできる"
            "状態にしてください。ここは自動化できません。\n"
            "終わったら下のボタンを押してください。",
            detect="manual"))
        argv = [adb] + (["-s", serial] if serial else []) + \
            ["reboot", "bootloader"]
        steps.append(WizardStep(
            "reboot", "fastbootモードへ再起動します",
            "下のボタンを押すと、端末がfastbootモードへ再起動します。\n"
            "fastboot画面が出ると自動で次へ進みます。",
            detect="fastboot", action=argv,
            action_label="fastbootモードへ再起動する"))
    else:
        steps.append(WizardStep(
            "easyblu", "EasyBLUは実行済みですか？",
            "端末はfastbootモードです。アンロックの前に、端末側で"
            "EasyBLU（CVE-2022-38181利用）を実行してアンロックできる"
            "状態にしておく必要があります（純正OSにOEMロック解除"
            "トグルは無いため）。\n"
            "まだの場合は電源キー長押しでAndroidに戻って実行し、"
            "もう一度fastbootモードでつないでください。\n"
            "実行済みなら下のボタンを押してください。",
            detect="manual"))
    steps.append(WizardStep(
        "product", "対象端末か確認しています",
        "fastbootのproductを確認しています。対象端末なら自動で"
        "次へ進みます。",
        detect="product"))
    steps.append(WizardStep(
        "unlock", "アンロックを実行します",
        "下のボタンを押すとアンロックを開始します。\n"
        "端末画面に確認が出たら、音量+キーで確定してください"
        "（自動化できません）。\n"
        "確定すると端末は初期化されます。解除が確認できると"
        "自動で次へ進みます。",
        detect="unlocked", action=fb + ["flashing", "unlock"],
        action_label="アンロックを実行する"))
    steps.append(WizardStep(
        "first-boot", "初期化後の起動を待ってください",
        "端末が初期化され、Androidが最初から起動します。"
        "初回起動は時間がかかります。\n"
        "起動したらUSBデバッグをもう一度ONにして、"
        "インストールへ進んでください。",
        detect="manual"))
    steps.append(WizardStep(
        "done", "アンロック完了です",
        "ブートローダーの解除を確認しました。"
        "インストールへ進めます。",
        detect="done"))
    return steps


def wizard_step_done(step: WizardStep, info: DeviceInfo) -> bool | None:
    """True/False for auto-detected steps, None when manual.

    Detection is read-only: it only looks at a DeviceInfo obtained
    from adb/fastboot listing and getvar, never writes.
    """
    if step.detect == "adb":
        return info.mode in ("adb", "recovery")
    if step.detect == "fastboot":
        return info.mode == "fastboot"
    if step.detect == "product":
        return info.mode == "fastboot" and \
            info.product == SUPPORTED_PRODUCT
    if step.detect == "unlocked":
        return info.unlocked is True
    return None

def validate_device_for_flash(info: DeviceInfo, expected_serial: str = "") -> list[str]:
    """Problems that must stop a real flash. Unknown unlocked blocks."""
    problems = []
    if info.mode != "fastboot":
        problems.append(f"端末がfastbootモードではありません (現在: {info.mode})")
    if info.product != SUPPORTED_PRODUCT:
        problems.append(
            f"fastboot product が {SUPPORTED_PRODUCT} ではありません "
            f"(取得値: {info.product or '不明'})")
    if info.unlocked is not True:
        state = "ロックされています" if info.unlocked is False else "不明です"
        problems.append(f"ブートローダーのアンロック状態が{state} (unlocked: yes が必須)")
    if expected_serial and info.serial != expected_serial:
        problems.append(
            f"端末が入れ替わっています (確認時: {expected_serial} / 現在: {info.serial or '不明'})")
    return problems


def assert_getvar_output(text: str, key: str, expected: str) -> str:
    """Return '' if getvar output proves key==expected, else a problem."""
    got = parse_getvar(text or "", key)
    if got.lower() == expected.lower():
        return ""
    return (f"getvar {key} の判定に失敗しました "
            f"(必要: {expected} / 取得値: {got or '不明'})。書き込みを中止します")


def recommend_profile(info: DeviceInfo) -> str | None:
    """'update' if the device already runs Mefes, 'first' if it is a
    supported non-Mefes device, None when we cannot tell."""
    if info.mefes_version or "mefes" in (info.model or "").lower() \
            or "mefes" in (info.build_id or "").lower():
        return "update"
    if info.mode in ("adb", "recovery") and info.model_ok:
        return "first"
    return None


def enter_fastboot(adb, fastboot, expected_serial="", emit=lambda m: None,
                   runner=None, sleep=None, timeout=120, poll=2):
    """Move an adb/recovery device into fastboot and re-validate it.

    Returns a validated DeviceInfo, or None (with guidance emitted).
    Never flashes anything. runner/sleep are injectable for tests.
    """
    sleep = sleep or time.sleep
    info = detect_device(adb, fastboot, runner=runner)
    if info.mode == "fastboot":
        problems = validate_device_for_flash(info, expected_serial)
        if problems:
            for prob in problems:
                emit(f"  {prob}")
            return None
        emit(f"  fastboot確認済み: serial={info.serial} product={info.product} unlocked=yes")
        return info
    if info.mode not in ("adb", "recovery"):
        emit(f"  fastbootへ移れません: {info.detail or info.mode}")
        emit("  USBケーブルと画面のUSBデバッグ許可を確認してください。"
             "電源オフの場合は電源ボタン長押し等でブートローダーに入ってから再試行してください。")
        return None
    if expected_serial and info.serial != expected_serial:
        emit(f"  端末が入れ替わっています (確認時: {expected_serial} / 現在: {info.serial})")
        return None
    if not info.model_ok:
        emit(f"  対象機種({SUPPORTED_MODEL})と確認できません "
             f"(model={info.model or '不明'} product={info.product or '不明'})")
        return None
    emit("  adb reboot bootloader を実行します")
    run = runner or (lambda cmd: _run(cmd))
    try:
        r = run([adb, "-s", info.serial, "reboot", "bootloader"])
        if getattr(r, "returncode", 0) != 0:
            emit(f"  adb reboot bootloader が失敗しました (rc={r.returncode})")
            return None
    except Exception as exc:
        emit(f"  adb reboot bootloader を実行できません: {exc}")
        return None
    waited = 0
    while waited <= timeout:
        sleep(poll)
        waited += poll
        info = detect_device(adb, fastboot, runner=runner)
        if info.mode == "fastboot":
            problems = validate_device_for_flash(info, expected_serial)
            if problems:
                for prob in problems:
                    emit(f"  {prob}")
                return None
            emit(f"  fastboot到達: serial={info.serial} product={info.product} unlocked=yes")
            return info
        if info.mode == "multiple":
            emit(f"  {info.detail}")
            return None
    emit(f"  {timeout}秒待ってもfastboot端末が現れませんでした。"
         "ケーブル/ドライバを確認するか、電源ボタン長押し等で"
         "ブートローダーに入ってから再試行してください。")
    return None


# -------------------------------------------------------------------- plan
@dataclass
class Step:
    title: str
    argv: list[str] | None = None      # None = guidance / manual step
    guidance: str = ""
    destructive: bool = False
    optional: bool = False
    kind: str = "cmd"                  # cmd|guidance|boot_wait|app_fetch
    params: dict = field(default_factory=dict)

    def display(self) -> str:
        if self.argv:
            return " ".join(_quote(a) for a in self.argv)
        return self.guidance


def _quote(arg: str) -> str:
    return f'"{arg}"' if (" " in arg or not arg) else arg


@dataclass
class InstallOptions:
    wipe: bool = False                 # explicit choice; False = keep data
    flash_vendor: bool = True
    flash_vbmeta: bool = True
    clear_bcb: bool = True             # check/clear before boot test
    reboot_after: bool = True
    profile: str = "update"            # first | update
    root_magisk: bool = False          # default OFF, explicit opt-in
    allow_partial_combo: bool = False  # advanced escape hatch; GUI never sets it


def validate_options(options: InstallOptions) -> list[str]:
    """Combo guard: refuse mismatched vendor/vbmeta/BCB combinations."""
    problems = []
    if options.profile not in ("first", "update"):
        problems.append(f"不明なプロファイルです: {options.profile!r}")
        return problems
    if not options.clear_bcb and not options.allow_partial_combo:
        problems.append("BCB自動確認/クリアを外すことはできません "
                        "(古いboot-recoveryで起動しなくなるため)")
    if options.profile == "first" and not options.allow_partial_combo:
        if not options.flash_vendor:
            problems.append("初回インストールでは vendor の書き込みが必須です")
        if not options.flash_vbmeta:
            problems.append("初回インストールでは vbmeta (純正) の書き込みが必須です")
        if not options.wipe:
            problems.append("初回インストールでは初期化 (wipe) が必須です")
    if options.flash_vendor != options.flash_vbmeta and not options.allow_partial_combo:
        problems.append("vendor と vbmeta はセットで書き込むか、"
                        "アップデートで両方とも省略してください (片方だけは不整合)")
    return problems


def validate_install_choice(info: DeviceInfo, options: InstallOptions) -> list[str]:
    """Guard using the detected device: a non-Mefes device may not use
    the update profile with a partial combo."""
    problems = validate_options(options)
    rec = recommend_profile(info)
    if rec == "first" and options.profile == "update" \
            and not options.allow_partial_combo:
        problems.append("この端末はまだMefesではないようです。"
                        "「初回インストール」を選んでください")
    # Already Mefes + first (wipe) is a legitimate re-install; the
    # GUI confirmation dialog states the data loss, so do not block.
    return problems


def build_plan(manifest: Manifest, base_dir: Path, options: InstallOptions,
               adb: str = "adb", fastboot: str = "fastboot",
               serial: str = "",
               image_paths: dict | None = None) -> list[Step]:
    """Build the exact command list. Pure function; executes nothing.

    Raises ValueError when the combo guard rejects the options, so a
    mismatched vendor/vbmeta/BCB combination cannot even be planned.
    """
    problems = validate_options(options)
    if problems:
        raise ValueError("組み合わせガード: " + " / ".join(problems))
    fb = [fastboot] + (["-s", serial] if serial else [])
    steps: list[Step] = []

    steps.append(Step(
        "fastbootへ自動遷移して端末を再確認",
        guidance="Android起動中なら adb reboot bootloader → fastboot待ち → "
                 f"product={SUPPORTED_PRODUCT} / unlocked=yes を判定する。"
                 "端末が入れ替わっていたら止まる。",
        kind="enter_fastboot",
        params={"timeout": 120, "expected_serial": serial},
    ))
    steps.append(Step("fastboot product を判定",
                      fb + ["getvar", "product"], kind="getvar_assert",
                      params={"key": "product", "expected": SUPPORTED_PRODUCT}))
    steps.append(Step("アンロック状態を判定 (unlocked: yes が必要)",
                      fb + ["getvar", "unlocked"], kind="getvar_assert",
                      params={"key": "unlocked", "expected": "yes"}))

    order = {"vbmeta": 0, "vendor": 1, "system": 2}
    for img in sorted(manifest.images, key=lambda i: order[i.partition]):
        if img.partition == "vendor" and not options.flash_vendor:
            continue
        if img.partition == "vbmeta" and not options.flash_vbmeta:
            continue
        # Stock vbmeta, no options. Never add --disable-* here.
        img_path = (Path(image_paths[img.partition])
                    if image_paths and img.partition in image_paths
                    else base_dir / img.file)
        steps.append(Step(
            f"{img.partition} を書き込む",
            fb + ["flash", img.partition, str(img_path.resolve())],
            destructive=True,
        ))

    if options.wipe:
        steps.append(Step("metadata を消去", fb + ["erase", "metadata"],
                          destructive=True))
        steps.append(Step("userdata を初期化 (データは消えます)",
                          fb + ["format:ext4", "userdata"], destructive=True))
        steps.append(Step("cache を初期化", fb + ["format:ext4", "cache"],
                          destructive=True))
    else:
        steps.append(Step(
            "データ保持 (wipeしない)",
            guidance="userdata/cache/metadata には触らない。"
                     "起動ループする場合はwipe付きでやり直す。",
        ))

    if options.reboot_after:
        steps.append(Step("再起動", fb + ["reboot"], kind="reboot"))
        steps.append(Step(
            "起動待ち＋BCB自動確認/クリア",
            guidance=(
                "adbで起動完了 (sys.boot_completed=1) を待つ。"
                "リカバリに落ちていたら para 先頭2KiBを確認し、"
                "boot-recovery が残っていれば2048バイトのゼロで上書き、"
                "sync後に読み戻して先頭2KiB=ゼロ かつ 0x20000 のENV保持を確認して再起動する。"
                "fastboot erase para は絶対にしない。"
            ),
            kind="boot_wait",
            params={"clear_bcb": options.clear_bcb, "timeout": 600},
        ))
    if options.root_magisk:
        steps += root_steps(manifest)
    return steps

def plan_text(steps: list[Step]) -> str:
    lines = []
    for i, step in enumerate(steps, 1):
        mark = " [破壊的]" if step.destructive else ""
        lines.append(f"{i:2d}. {step.title}{mark}\n    {step.display()}")
    return "\n".join(lines)


# -------------------------------------------------------------- BCB helpers
def bcb_is_dirty(head: bytes) -> bool:
    """True if the BCB head asks for recovery (stale boot-recovery)."""
    return b"boot-recovery" in head[:BCB_SIZE]


def env_intact(para_head: bytes) -> bool:
    return para_head[ENV_OFFSET:ENV_OFFSET + 6] == b"ENV_v1" or \
        b"ENV" in para_head[ENV_OFFSET:ENV_OFFSET + 64]



def parse_bcb(head: bytes) -> dict:
    """Parse BCB command/recovery fields from para head (first 2 KiB)."""
    def field(off, size):
        raw = head[off:off + size].split(b"\x00")[0]
        return raw.decode("utf-8", "replace").strip()
    return {"command": field(0, 32), "status": field(32, 32),
            "recovery": field(64, 768)}


def _adb_cmd(adb, serial, *args):
    return [adb] + (["-s", serial] if serial else []) + list(args)


def read_para_head(adb, serial="", runner=None):
    """Read para head incl. ENV area via adb exec-out (recovery root)."""
    run = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, timeout=30))
    r = run(_adb_cmd(adb, serial, "exec-out", "dd",
                     f"if={PARA_DEVICE}", "bs=1024", "count=129"))
    return r.stdout or b""


def clear_bcb(adb, serial="", emit=lambda m: None, runner=None):
    """Zero ONLY the first 2048 bytes of para; verify ENV at 0x20000.

    Never uses conv= (recovery toybox dd rejects it) and never erases para.
    Returns True only after readback proves head=zero and ENV intact.
    """
    import tempfile
    run = runner or (lambda cmd: subprocess.run(cmd, capture_output=True,
                                                text=True, timeout=60))
    with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as fh:
        fh.write(b"\x00" * BCB_SIZE)
        zero = fh.name
    try:
        for cmd in (
            _adb_cmd(adb, serial, "push", zero, "/tmp/zero2k.bin"),
            _adb_cmd(adb, serial, "shell", "dd", "if=/tmp/zero2k.bin",
                     f"of={PARA_DEVICE}", "bs=2048", "count=1"),
            _adb_cmd(adb, serial, "shell", "sync"),
        ):
            r = run(cmd)
            if getattr(r, "returncode", 0) != 0:
                emit(f"  BCBクリア失敗: {' '.join(cmd)} rc={r.returncode}")
                return False
    finally:
        Path(zero).unlink(missing_ok=True)
    head = read_para_head(adb, serial, runner=runner)
    ok = head[:BCB_SIZE] == b"\x00" * BCB_SIZE and env_intact(head)
    emit("  BCBクリア確認: 先頭2KiB=ゼロ, ENV保持" if ok
         else "  BCBクリア後の読み戻しが一致しません")
    return ok


def wait_for_boot(adb, serial="", emit=lambda m: None, should_cancel=None,
                  timeout=600, clear_bcb_flag=True, poll=3,
                  runner=None, sleep=None):
    """Wait for sys.boot_completed=1; auto-clear a stale BCB in recovery.

    States: fastboot/none -> keep waiting; recovery -> check BCB, clear
    if dirty, reboot; device + boot_completed=1 -> done.
    """
    import time as _time
    sleep = sleep or _time.sleep
    run = runner or (lambda cmd: subprocess.run(cmd, capture_output=True,
                                                text=True, timeout=15))
    waited = 0
    recovery_since = None
    cleared = False
    while waited <= timeout:
        if should_cancel and should_cancel():
            emit("  起動待ちを中止しました")
            return False
        try:
            r = run([adb, "devices"])
            devices = dict(parse_adb_devices(r.stdout or ""))
        except Exception:
            devices = {}
        state = devices.get(serial) if serial else (
            next(iter(devices.values())) if len(devices) == 1 else None)
        if state == "device":
            recovery_since = None
            try:
                r = run(_adb_cmd(adb, serial, "shell", "getprop",
                                 "sys.boot_completed"))
                if (r.stdout or "").strip() == "1":
                    emit("  起動完了を確認しました")
                    return True
            except Exception:
                pass
        elif state == "recovery":
            if recovery_since is None:
                recovery_since = waited
                emit("  リカバリ状態を検出。BCBを確認します")
            if clear_bcb_flag and not cleared and waited - recovery_since >= 6:
                head = read_para_head(adb, serial, runner=runner)
                bcb = parse_bcb(head)
                emit(f"  BCB command={bcb['command']!r} "
                     f"recovery={bcb['recovery'][:80]!r}")
                if bcb_is_dirty(head):
                    if not clear_bcb(adb, serial, emit, runner=runner):
                        return False
                    cleared = True
                    run(_adb_cmd(adb, serial, "reboot"))
                    emit("  BCBクリア後に再起動しました")
                    recovery_since = None
                else:
                    emit("  BCBは正常です。リカバリ画面で再起動を選んでください")
                    return False
        if waited % 60 == 0 and waited:
            emit(f"  起動待ち中… {waited}秒 (初回起動は数分かかります)")
        sleep(poll)
        waited += poll
    emit("  起動待ちがタイムアウトしました。画面を確認してください")
    return False


# ------------------------------------------------------------------ journal
JOURNAL_NAME = "mefes-install-journal.json"
LOG_NAME = "mefes-install.log"


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def journal_path(base_dir: Path) -> Path:
    return Path(base_dir) / JOURNAL_NAME


def log_path(base_dir: Path) -> Path:
    return Path(base_dir) / LOG_NAME


def start_journal(path: Path, manifest: Manifest, options: InstallOptions,
                  selected_apps: list[str], serial: str = "",
                  total_steps: int = 0) -> dict:
    """Create/overwrite the install journal. Called only for real runs."""
    data = {
        "started_at": _now_iso(),
        "updated_at": _now_iso(),
        "status": "running",          # running | completed | partial | failed | cancelled
        "manifest_name": manifest.name,
        "manifest_version": manifest.version,
        "profile": options.profile,
        "wipe": options.wipe,
        "flash_vendor": options.flash_vendor,
        "flash_vbmeta": options.flash_vbmeta,
        "clear_bcb": options.clear_bcb,
        "selected_apps": list(selected_apps),
        "serial": serial,
        "total_steps": total_steps,
        "completed_steps": [],
        "failed_step": None,
        "partial_failures": [],
        "detail": "",
    }
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2),
                          encoding="utf-8")
    return data


def _save_journal(path: Path, data: dict) -> None:
    data["updated_at"] = _now_iso()
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2),
                          encoding="utf-8")


def load_journal(path: Path) -> dict | None:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def journal_record(path: Path, index: int, title: str, status: str,
                   detail: str = "") -> None:
    data = load_journal(path)
    if data is None:
        return
    if status == "completed":
        done = data.setdefault("completed_steps", [])
        if index not in done:
            done.append(index)
    elif status in ("failed", "cancelled"):
        data["failed_step"] = {"index": index, "title": title}
        data["status"] = status
        data["detail"] = detail
    elif status == "partial_failure":
        data.setdefault("partial_failures", []).append(
            {"index": index, "title": title, "detail": detail})
    _save_journal(path, data)


def finish_journal(path: Path, status: str, detail: str = "") -> None:
    data = load_journal(path)
    if data is None:
        return
    data["status"] = status
    if detail:
        data["detail"] = detail
    _save_journal(path, data)


def incomplete_journal(base_dir: Path) -> dict | None:
    """Journal of an interrupted/failed real run, else None."""
    data = load_journal(journal_path(base_dir))
    if data and data.get("status") in ("running", "failed", "cancelled"):
        return data
    return None


def resume_advice(data: dict) -> str:
    done = len(data.get("completed_steps") or [])
    total = data.get("total_steps") or "?"
    failed = data.get("failed_step") or {}
    lines = [
        f"前回のインストールが途中で止まっています "
        f"({data.get('manifest_name')} {data.get('manifest_version')}, "
        f"開始 {data.get('started_at')}, 完了 {done}/{total} ステップ)。",
    ]
    if failed:
        lines.append(f"止まった場所: ステップ{failed.get('index', 0) + 1} "
                     f"「{failed.get('title', '')}」")
    lines.append(
        "同じ設定でもう一度実行すれば、書き込み済みパーティションは"
        "同じイメージで上書きされるだけなので、そのまま再試行できます。"
        "端末がfastbootのままならケーブルを抜かずに再試行してください。")
    if data.get("wipe"):
        lines.append("前回は初期化 (wipe) を選んでいました。"
                     "userdataは既に消えている可能性があります。")
    return "\n".join(lines)


def restore_guidance() -> str:
    return (
        "ケーブルをつないだまま、同じ設定でもう一度実行してください。"
        "書き込み済みの部分は同じ内容で上書きされるだけです。\n"
        "（para は erase しないでください）"
    )


# ------------------------------------------------------------------ execute
@dataclass
class ExecEvent:
    kind: str        # step | output | done | error | cancelled
    message: str
    step_index: int = -1


def execute_plan(steps: list[Step], dry_run: bool = True,
                 should_cancel=None, on_event=None,
                 context: dict | None = None) -> bool:
    """Run a plan. dry_run=True (default) prints commands, runs nothing.

    Real-run safety:
    - A destructive step may only run after a getvar_assert step has
      proven product/unlocked from actual fastboot output in this run.
    - enter_fastboot re-detects the device (swap detection) and moves
      an adb device into fastboot automatically.
    - Optional steps (app prefetch/install) never fail the whole run;
      they are collected as partial failures.
    - Cancellation is only honoured between steps, never mid-flash.
    - context may carry journal_path / log_path for state recording,
      and runner/popen/sleep/fetcher injections for tests.
    """
    ctx = context if context is not None else {}
    partial: list[str] = []
    failed_apps: set[str] = set()
    gate_passed = False
    journal = ctx.get("journal_path") if not dry_run else None
    log_file = ctx.get("log_path") if not dry_run else None

    def emit(kind, message, idx=-1):
        if log_file:
            try:
                with Path(log_file).open("a", encoding="utf-8") as fh:
                    fh.write(f"{_now_iso()} {message}\n")
            except OSError:
                pass
        if on_event:
            on_event(ExecEvent(kind, message, idx))

    def fail(i, step, message):
        if step.optional:
            partial.append(step.title)
            if step.params.get("app_id"):
                failed_apps.add(step.params["app_id"])
            emit("partial", f"  (任意ステップ失敗・続行) {message}", i)
            if journal:
                journal_record(journal, i, step.title, "partial_failure", message)
            return True   # keep going
        emit("error", message, i)
        if journal:
            journal_record(journal, i, step.title, "failed", message)
        return False

    for i, step in enumerate(steps):
        if should_cancel and should_cancel():
            emit("cancelled", f"ステップ{i + 1}の前で中止しました", i)
            if journal:
                journal_record(journal, i, step.title, "cancelled")
            ctx["partial_failures"] = partial
            return False
        emit("step", f"[{i + 1}/{len(steps)}] {step.title}", i)

        if step.destructive and not dry_run and not gate_passed:
            msg = ("端末ゲート (getvar判定) を通っていないため、"
                   f"破壊的ステップ「{step.title}」を実行しません")
            if not fail(i, step, msg):
                ctx["partial_failures"] = partial
                return False
            continue

        if step.params.get("app_id") in failed_apps and step.kind == "cmd":
            emit("output", "  前段のアプリ取得に失敗しているためスキップします", i)
            if journal:
                journal_record(journal, i, step.title, "completed", "skipped")
            continue

        if step.kind in ("boot_wait", "app_fetch", "app_prefetch",
                         "enter_fastboot", "getvar_assert",
                         "image_fetch", "root_patch"):
            if step.guidance:
                emit("output", f"  {step.guidance}", i)
            if step.argv:
                emit("output", f"  $ {step.display()}", i)
            if dry_run:
                emit("output", "  (dry-run: 実行しません)", i)
                continue
            ok = True
            if step.kind == "boot_wait":
                ok = wait_for_boot(
                    ctx.get("adb", "adb"), ctx.get("serial", ""),
                    emit=lambda m: emit("output", m, i),
                    should_cancel=should_cancel,
                    timeout=step.params.get("timeout", 600),
                    clear_bcb_flag=step.params.get("clear_bcb", True),
                    runner=ctx.get("runner"), sleep=ctx.get("sleep"))
            elif step.kind == "enter_fastboot":
                info = enter_fastboot(
                    ctx.get("adb", "adb"), ctx.get("fastboot", "fastboot"),
                    expected_serial=step.params.get("expected_serial", "")
                    or ctx.get("serial", ""),
                    emit=lambda m: emit("output", m, i),
                    runner=ctx.get("runner"), sleep=ctx.get("sleep"),
                    timeout=step.params.get("timeout", 120))
                ok = info is not None
                if ok:
                    ctx["serial"] = info.serial
            elif step.kind == "getvar_assert":
                run = ctx.get("runner") or (lambda cmd: _run(cmd))
                try:
                    r = run(step.argv)
                    out = (r.stdout or "") + (r.stderr or "")
                    for line in out.splitlines():
                        emit("output", "  " + line, i)
                    problem = assert_getvar_output(
                        out, step.params["key"], step.params["expected"])
                except Exception as exc:
                    problem = f"getvarを実行できません: {exc}"
                if problem:
                    ok = False
                    emit("output", f"  {problem}", i)
                elif step.params["key"] == "unlocked":
                    gate_passed = True
            elif step.kind == "image_fetch":
                img = ctx["manifest"].image(step.params["partition"])
                fetcher = ctx.get("image_fetcher") or (
                    lambda m, i, c, emit: resolve_image(
                        m, i, ctx["base_dir"], c, fetch=True))
                try:
                    path = fetcher(ctx["manifest"], img, ctx["rom_cache_dir"],
                                   emit=lambda m: emit("output", m, i))
                    ctx.setdefault("image_paths", {})[img.partition] = path
                    emit("output", f"  {img.partition}: {path} (SHA-256照合済み)", i)
                except Exception as exc:
                    emit("output", f"  {img.partition} の取得に失敗: {exc}", i)
                    ok = False
            elif step.kind == "root_patch":
                runner = ctx.get("root_runner")
                if runner is None:
                    emit("output", "  root化は準備中のため実行しません", i)
                    ok = False
                else:
                    try:
                        ok = bool(runner(emit=lambda m: emit("output", m, i)))
                    except Exception as exc:
                        emit("output", f"  root化に失敗: {exc}", i)
                        ok = False
            else:  # app_fetch / app_prefetch
                app = ctx["apps_by_id"][step.params["app_id"]]
                fetcher = ctx.get("fetcher") or fetch_app
                try:
                    path = fetcher(app, ctx["apk_dir"],
                                   emit=lambda m: emit("output", m, i))
                    emit("output", f"  {app.name}: {path} (SHA-256照合済み)", i)
                except Exception as exc:
                    emit("output", f"  {app.name} の取得に失敗: {exc}", i)
                    ok = False
            if not ok:
                if not fail(i, step,
                            f"ステップ{i + 1}「{step.title}」で止まりました"):
                    ctx["partial_failures"] = partial
                    return False
                continue
            if journal:
                journal_record(journal, i, step.title, "completed")
            continue

        if step.argv is None:
            emit("output", f"  (案内) {step.guidance}", i)
            if journal:
                journal_record(journal, i, step.title, "completed")
            continue
        emit("output", f"  $ {step.display()}", i)
        if dry_run:
            emit("output", "  (dry-run: 実行しません)", i)
            continue
        popen = ctx.get("popen") or subprocess.Popen
        try:
            proc = popen(step.argv, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, bufsize=1)
        except OSError as exc:
            if not fail(i, step, f"コマンドを実行できません: {exc}"):
                ctx["partial_failures"] = partial
                return False
            continue
        if proc.stdout is not None:
            for line in proc.stdout:
                emit("output", "  " + line.rstrip(), i)
        rc = proc.wait()
        if rc != 0 and step.kind == "reboot":
            # fastboot reboot often dies with usb_read Protocol error
            # exactly because the device left fastboot and is booting.
            # That is not a failure: the boot_wait step after this
            # decides by sys.boot_completed.
            emit("output",
                 f"  再起動コマンドはエラーでした (rc={rc}) が、"
                 "端末が起動するか確認します。", i)
        elif rc != 0:
            msg = (f"ステップ{i + 1}「{step.title}」で止まりました (rc={rc})。"
                   "ケーブルを確認して、もう一度実行してください。")
            if not fail(i, step, msg):
                ctx["partial_failures"] = partial
                return False
            continue
        if journal:
            journal_record(journal, i, step.title, "completed")

    ctx["partial_failures"] = partial
    if partial:
        emit("partial",
             "OSのインストールは完了しましたが、任意アプリの一部が失敗しました: "
             + ", ".join(partial)
             + "。「アプリだけ再試行」で後から入れ直せます。")
        if journal:
            finish_journal(journal, "partial", ", ".join(partial))
    else:
        emit("done", "完了しました" if not dry_run
             else "dry-run完了 (端末には何も書き込んでいません)")
        if journal:
            finish_journal(journal, "completed")
    return True

def image_prefetch_steps(manifest: Manifest,
                         options: InstallOptions) -> list[Step]:
    """Fetch release images BEFORE any destructive step.

    Device-source images are not fetched here; they must already be
    resolved (bundled or extracted) before the plan runs.
    """
    steps = []
    for img in manifest.images:
        if img.source != "release":
            continue
        if img.partition == "vendor" and not options.flash_vendor:
            continue
        if img.partition == "vbmeta" and not options.flash_vbmeta:
            continue
        steps.append(Step(
            f"{img.partition} を先に取得・検証",
            guidance=(f"{image_url(manifest, img)} → キャッシュ "
                      f"(SHA-256 {img.sha256[:12]}… を照合。"
                      "同梱ファイルが一致すればダウンロードしません)"),
            kind="image_fetch", params={"partition": img.partition},
        ))
    return steps


# ----------------------------------------------------------- optional apps
@dataclass
class AppEntry:
    id: str
    name: str
    package: str
    version: str = ""
    url: str = ""            # official download URL (https only)
    file: str = ""           # local APK filename in package / cache
    sha256: str = ""
    size: int = 0
    default_checked: bool = False
    note: str = ""
    set_home: bool = False   # e.g. Lawnchair: set HOME role after install


def load_apps(manifest_path: Path) -> list[AppEntry]:
    data = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    apps = []
    for raw in data.get("apps", []):
        app = AppEntry(**raw)
        if app.url and not app.url.startswith("https://"):
            raise ValueError(f"app {app.id}: download URL must be https")
        if app.sha256 and not re.fullmatch(r"[0-9a-fA-F]{64}", app.sha256):
            raise ValueError(f"app {app.id}: bad sha256")
        apps.append(app)
    return apps


def default_selected_apps(apps: list[AppEntry]) -> list[str]:
    return [a.id for a in apps if a.default_checked]


def download_app(app: AppEntry, cache_dir: Path, progress=None,
                 timeout: int = 30, retries: int = 2, opener=None,
                 sleep=None) -> Path:
    """Download (https) + SHA-256 verify an APK into cache_dir.

    Reuses a cached file only if its hash already matches. Each attempt
    has a socket timeout; network failures retry from scratch and the
    .part file is removed on final failure. A hash mismatch is deleted,
    never installed.
    """
    import urllib.request

    sleep = sleep or time.sleep
    open_url = opener or urllib.request.urlopen
    cache_dir.mkdir(parents=True, exist_ok=True)
    dest = cache_dir / (app.file or f"{app.id}.apk")
    if dest.is_file() and app.sha256 and sha256_file(dest) == app.sha256.lower():
        return dest
    if not app.url:
        raise ValueError(f"{app.name}: ダウンロードURLがmanifestにありません")
    tmp = dest.with_suffix(dest.suffix + ".part")
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                app.url, headers={"User-Agent": "MefesInstaller/0.2"})
            done = 0
            with open_url(req, timeout=timeout) as resp, tmp.open("wb") as fh:
                total = int(resp.headers.get("Content-Length") or app.size or 0)
                while True:
                    buf = resp.read(1024 * 256)
                    if not buf:
                        break
                    fh.write(buf)
                    done += len(buf)
                    if progress:
                        progress(app.id, done, total)
            break
        except Exception as exc:  # network error / timeout: retry
            last_exc = exc
            tmp.unlink(missing_ok=True)
            if attempt < retries:
                sleep(2 * (attempt + 1))
    else:
        raise ValueError(
            f"{app.name}: {retries + 1}回試しても取得できませんでした ({last_exc})")
    if app.sha256:
        digest = sha256_file(tmp)
        if digest != app.sha256.lower():
            tmp.unlink(missing_ok=True)
            raise ValueError(f"{app.name}: SHA-256不一致のため破棄しました ({digest})")
    tmp.replace(dest)
    return dest

def app_prefetch_steps(apps: list[AppEntry], selected_ids: list[str],
                       apk_dir: Path) -> list[Step]:
    """Fetch+verify selected APKs BEFORE any destructive step.

    Each step is optional: a network failure must not fail the OS
    install; the app is skipped later and reported as partial success.
    """
    chosen = [a for a in apps if a.id in set(selected_ids)]
    steps = []
    for app in chosen:
        apk = apk_dir / (app.file or f"{app.id}.apk")
        steps.append(Step(
            f"{app.name} を先に取得・検証",
            guidance=f"{app.url or '(同梱APK)'} → {apk} "
                     f"(SHA-256 {app.sha256[:12]}… を照合。失敗してもOS導入は続行)",
            kind="app_prefetch", optional=True, params={"app_id": app.id},
        ))
    return steps


def app_install_steps(apps: list[AppEntry], selected_ids: list[str],
                      apk_dir: Path, adb: str = "adb",
                      serial: str = "",
                      include_boot_wait: bool = True,
                      include_fetch: bool = True) -> list[Step]:
    """Steps after first boot: wait, then adb install each app.

    Install steps are optional (partial success). With
    include_fetch=False the APKs are assumed prefetched already.
    """
    chosen = [a for a in apps if a.id in set(selected_ids)]
    if not chosen:
        return []
    adbcmd = [adb] + (["-s", serial] if serial else [])
    steps = [Step(
        "起動完了を待つ (任意アプリ導入前)",
        guidance="adbで sys.boot_completed=1 を確認してから進む。"
                 "初回起動は数分かかることがある。",
        kind="boot_wait", params={"clear_bcb": True, "timeout": 600},
    )] if include_boot_wait else []
    for app in chosen:
        apk = apk_dir / (app.file or f"{app.id}.apk")
        if include_fetch:
            steps.append(Step(
                f"{app.name} を取得・検証",
                guidance=f"{app.url or '(同梱APK)'} → {apk} "
                         f"(SHA-256 {app.sha256[:12]}… を照合してから入れる)",
                kind="app_fetch", optional=True, params={"app_id": app.id},
            ))
        steps.append(Step(f"{app.name} をインストール",
                          adbcmd + ["install", "-r", str(apk)],
                          optional=True, params={"app_id": app.id}))
        if app.set_home:
            steps.append(Step(
                f"{app.name} をホームアプリにする",
                adbcmd + ["shell", "cmd", "role", "add-role-holder",
                          "--user", "0", "android.app.role.HOME", app.package],
                optional=True, params={"app_id": app.id},
            ))
    return steps

def fetch_app(app: AppEntry, apk_dir: Path, emit=lambda m: None,
              progress=None, timeout: int = 30, retries: int = 2) -> Path:
    """Use bundled APK if its hash matches, else download + verify."""
    apk_dir = Path(apk_dir)
    bundled = apk_dir / (app.file or f"{app.id}.apk")
    if bundled.is_file() and app.sha256 and \
            sha256_file(bundled) == app.sha256.lower():
        emit(f"  同梱APKを使用: {bundled.name}")
        return bundled
    emit(f"  公式配布元から取得: {app.url}")
    return download_app(app, apk_dir, progress=progress,
                        timeout=timeout, retries=retries)
