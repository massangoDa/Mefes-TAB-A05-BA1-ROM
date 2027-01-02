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
import binascii
import hashlib
import os
import threading
import json
import re
import shutil
import struct
import subprocess
import queue

import bootseq
import hidden_process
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
    # download. device: never redistributed by Mefes (vendor/vbmeta
    # contain proprietary binaries); fetched from the official
    # PixelTouch EOS package, or extracted from the user's device.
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
    # Tools-only patch version, decoupled from the ROM version above:
    # version/release_tag pin the ROM and its cache dir, so a tools-only
    # fix must not bump them (that would orphan users' ROM cache and
    # repoint the system.img download). Empty = same as version.
    tools_version: str = ""
    root: dict = field(default_factory=dict)

    @property
    def display_version(self) -> str:
        """Version shown to users: tools patch + ROM it installs."""
        if self.tools_version and self.tools_version != self.version:
            return f"{self.tools_version} (ROM {self.version})"
        return self.version

    @classmethod
    def load(cls, path: Path) -> "Manifest":
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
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
            tools_version=str(data.get("tools_version", "")),
            root=data.get("root", {}) or {},
        )

    def image(self, partition: str) -> ImageEntry:
        for img in self.images:
            if img.partition == partition:
                return img
        raise KeyError(partition)


_SHA_CACHE: dict = {}
_SHA_CACHE_LOCK = threading.Lock()


def sha256_file(path: Path, progress=None, chunk: int = 8 * 1024 * 1024) -> str:
    """SHA-256 of a file, memoized per process on (inode, size, mtime).

    The GUI resolves images (hash check) and then builds the install
    plan (hash check again) in one process; without this the same
    2.3GB was hashed over and over.  A changed file has a different
    mtime/inode and is hashed fresh.
    """
    st = path.stat()
    key = (str(path.resolve()), st.st_ino, st.st_size, st.st_mtime_ns)
    with _SHA_CACHE_LOCK:
        cached = _SHA_CACHE.get(key)
    if cached is not None:
        if progress:
            progress(st.st_size, st.st_size)
        return cached
    h = hashlib.sha256()
    total = st.st_size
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
    digest = h.hexdigest()
    with _SHA_CACHE_LOCK:
        _SHA_CACHE[key] = digest
    return digest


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
            progress=(lambda d, t, p=img.partition:
                      progress(p, d, t, "確認")) if progress else None,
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


def _per_user_base(kind: str, platform: str = "",
                   home: Path | None = None,
                   environ: dict | None = None) -> Path:
    """Per-user cache/state base (never the executable folder).

    The install folder may be read-only (Program Files, a mounted
    zip, a shared folder); journal/log/APK cache must not live
    there or the run dies halfway through writing them.
    """
    import os
    import sys
    platform = platform or sys.platform
    environ = os.environ if environ is None else environ
    home = Path.home() if home is None else Path(home)
    if platform.startswith("win"):
        base = Path(environ.get("LOCALAPPDATA")
                    or home / "AppData" / "Local")
        return base / "Mefes"
    if platform == "darwin":
        return (home / "Library"
                / ("Caches" if kind == "cache" else "Application Support")
                / "Mefes")
    if kind == "cache":
        base = Path(environ.get("XDG_CACHE_HOME") or home / ".cache")
    else:
        base = Path(environ.get("XDG_STATE_HOME")
                    or home / ".local" / "state")
    return base / "Mefes"


def default_state_dir(platform: str = "", home: Path | None = None,
                      environ: dict | None = None) -> Path:
    """Journal/log/lock live here (LOCALAPPDATA on Windows)."""
    return _per_user_base("state", platform, home, environ)


def default_apk_cache_dir(platform: str = "", home: Path | None = None,
                          environ: dict | None = None) -> Path:
    """Downloaded optional-app APKs live in the per-user cache."""
    return _per_user_base("cache", platform, home, environ) / "apps"


class SingleInstanceLock:
    """One GUI at a time: two windows would fight over the same
    cache, journal and device.  Non-blocking OS file lock in the
    state dir; released by the OS if the process dies, so a crash
    never leaves a stale lock behind."""

    def __init__(self, state_dir: Path | None = None):
        self.dir = Path(state_dir) if state_dir else default_state_dir()
        self.path = self.dir / "mefes-tools.lock"
        self._fh = None

    def acquire(self) -> bool:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            fh = open(self.path, "a+")
        except OSError:
            return True  # cannot lock: do not block the user
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(),
                            fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        try:
            fh.seek(0); fh.truncate()
            fh.write(str(os.getpid())); fh.flush()
        except OSError:
            pass
        return True

    def release(self) -> None:
        fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()


def _file_matches(path: Path, sha256: str, size: int = 0,
                  progress=None, partition: str = "") -> bool:
    if not path.is_file() or (size and path.stat().st_size != size):
        return False
    digest = sha256_file(
        path,
        progress=(lambda d, t: progress(partition, d, t, "確認"))
        if progress else None)
    return digest == sha256.lower()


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
    if _file_matches(dest, img.sha256, img.size,
                     progress=progress, partition=img.partition):
        return dest
    tmp = dest.with_suffix(dest.suffix + f".{os.getpid()}.part")
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "MefesTools/1.0"})
            done = 0
            with open_url(req, timeout=timeout) as resp, tmp.open("wb") as fh:
                total = int(resp.headers.get("Content-Length") or img.size or 0)
                while True:
                    buf = resp.read(1024 * 1024)
                    if not buf:
                        break
                    fh.write(buf)
                    done += len(buf)
                    if progress:
                        # Work units: download (size) + hash (size).
                        progress(img.partition, done, total * 2, "取得")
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
        if retries > 0:
            return download_image(manifest, img, cache_dir,
                                  progress=progress, timeout=timeout,
                                  retries=retries - 1, opener=opener,
                                  sleep=sleep)
        raise ValueError(f"{img.partition}: サイズ不一致のため破棄しました")
    digest = sha256_file(
        tmp,
        progress=(lambda d, t: progress(
            img.partition, t + d, t * 2, "確認")) if progress else None)
    if digest != img.sha256.lower():
        tmp.unlink(missing_ok=True)
        if retries > 0:
            return download_image(manifest, img, cache_dir,
                                  progress=progress, timeout=timeout,
                                  retries=retries - 1, opener=opener,
                                  sleep=sleep)
        raise ValueError(f"{img.partition}: SHA-256不一致のため破棄しました ({digest})")
    tmp.replace(dest)
    return dest



# ------------------------------------------------------- vendor patch
# The Mefes vendor is generated on the user's PC from the vendor
# image fetched/extracted for them, by the transformation
# rules below.  No vendor-derived byte fragments are distributed:
# the only embedded texts are Mefes' own SELinux appends.  The
# rules reproduce the verified vendor-mefes13-v4 image byte for
# byte from any accepted base (stock, or an earlier Mefes vendor),
# and the result is kept only on an exact target SHA-256 match.
VENDOR_IMAGE_SIZE = 891289600
VENDOR_TARGET_SHA256 = (
    "53e3c9bbe3f4f9c126a270d0943884603f7e48ec14a0029173bfa1d6e0aa7d0f")
VENDOR_BASE_SHA256 = frozenset({
    # stock vendor extracted from TAB-A05-BA1
    "208029f309340b447e08f7eee98fa4e5934be12414eac5757097bcb6026e0f05",
    # earlier Mefes vendor stages (v1 / v2 / v3)
    "bb6013ba74cc2de4d69fab9a0bb0ba32ab314254a3972e2f5fb3d7a9020aca0d",
    "3eec3a0f2a715823c7b861cfb4c8f34cd2d98c58117b9f74353c4b2da7b30407",
    "f107fe6fe08cbfcb1e0ff3662b7b856063d82b6dea8ca6edbc4c36a19c82df73",
})
# Fixed timestamp for deletion metadata (inode dtime, superblock
# wtime) so generation is reproducible and matches the verified
# image regardless of when it runs.
_VENDOR_FIXED_TIME = 1798717376
# Superblock s_kbytes_written of the verified image after the
# deletion step; fixed for the same reproducibility reason.
_VENDOR_KBYTES_WRITTEN = 684

_VENDOR_SELINUX_APPENDS = {
    '/etc/selinux/vendor_sepolicy.cil': b'; Mefes vendor-v4 SELinux append for /vendor/etc/selinux/vendor_sepolicy.cil\n; Base: vendor-mefes13-v3.img sha256 f107fe6fe08cbfcb1e0ff3662b7b856063d82b6dea8ca6edbc4c36a19c82df73\n; NOT applied. Append at end of vendor_sepolicy.cil in vendor-v4 build.\n; Evidence: logs/logcat-avb19.txt, logs/analysis-vendor-v4-selinux.log\n;\n; init.mt8168.rc writes /dev/wmtWifi "1"/"0" (WiFi power control).\n(allow vendor_init_28_0 wmtWifi_device (chr_file (write open)))\n; MTK audio HAL writes to audioserver-owned pipe (fifo) at AudioFlinger start.\n(allow mtk_hal_audio audioserver_28_0 (fifo_file (write)))\n; OMX mediacodec reads ro.mtk_crossmount_support / ro.mtk_deinterlace_support.\n; Pair with vendor_property_contexts.append relabeling those two props to\n; vendor_default_prop; do NOT allow default_prop broadly.\n(allow mediacodec_28_0 vendor_default_prop_28_0 (file (read getattr map open)))\n; system_server getattr /proc/last_kmsg x2/boot: diagnostic only, no allow.\n(dontaudit system_server_28_0 proc_last_kmsg (file (getattr)))\n',
    '/etc/selinux/vendor_property_contexts': b'# Mefes vendor-v4 append for /vendor/etc/selinux/vendor_property_contexts\n# NOT applied. Without this, ro.mtk_* falls back to plat default_prop and\n# mediacodec is denied (16x in logcat-avb19). Exact names only, no ro.mtk. prefix.\nro.mtk_crossmount_support    u:object_r:vendor_default_prop:s0\nro.mtk_deinterlace_support   u:object_r:vendor_default_prop:s0\n',
    '/etc/selinux/vendor_file_contexts': b'# Mefes vendor-v4 append for /vendor/etc/selinux/vendor_file_contexts\n# NOT applied. libpq_cust.so is vendor_file today while libpq_prot.so and\n# libpq_cust_base.so are same_process_hal_file; bootanim/zygote open denied.\n# IMPORTANT: contexts alone do not relabel the existing inode in the image.\n# Builder must also ea_set security.selinux=u:object_r:same_process_hal_file:s0\n# on /lib/libpq_cust.so and /lib64/libpq_cust.so (preserve uid/gid/mode).\n/vendor/lib(64)?/libpq_cust\\.so\t\tu:object_r:same_process_hal_file:s0\n',
}

# odm payloads that must go: GMS leftovers whose absence of GMS
# makes them FATAL, plus the GoogleTTS voice data under /odm/tts.
_VENDOR_REMOVE_ROOTS = (
    "/odm/app/Drive", "/odm/app/GmailPrebuilt", "/odm/app/GoogleTTS",
    "/odm/app/MarkupGoogle",
    "/odm/app/NexusWallpapersStubPrebuilt2017", "/odm/app/Photos",
    "/odm/app/PixelLiveWallpapersPrebuilt2018", "/odm/app/talkback",
    "/odm/tts",
)


def _crc16(crc: int, data: bytes) -> int:
    # Linux lib/crc16 (poly 0x8005, reflected); group descriptor
    # checksums (gdt_csum) use it over uuid + group + descriptor.
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


class _VendorExt4:
    """Minimal ext4 editor for the vendor transformation.

    Only what the rules need, on the exact filesystem shape of
    the accepted bases (4 KiB blocks, 256-byte inodes, 32-byte
    group descriptors, no metadata_csum): path lookup, in-place
    file rewrite within existing extents, directory unlink with
    bitmap/descriptor/superblock accounting, and setting an
    inode-body security.selinux xattr.  Anything unexpected
    raises ValueError and nothing is kept.
    """

    BS = 4096

    def __init__(self, data: bytearray):
        self.d = data
        sb = data[1024:2048]
        if struct.unpack_from("<H", sb, 56)[0] != 0xEF53:
            raise ValueError("vendor: ext4イメージではありません")
        self.blocks = struct.unpack_from("<I", sb, 4)[0]
        if struct.unpack_from("<I", sb, 24)[0] != 2:  # 4 KiB blocks
            raise ValueError("vendor: 想定外のブロックサイズです")
        self.bpg = struct.unpack_from("<I", sb, 32)[0]
        self.ipg = struct.unpack_from("<I", sb, 40)[0]
        self.inode_size = struct.unpack_from("<H", sb, 88)[0]
        ro_compat = struct.unpack_from("<I", sb, 100)[0]
        if self.inode_size != 256 or ro_compat & 0x0400:
            raise ValueError("vendor: 想定外のext4形式です")
        self.uuid = bytes(sb[104:120])
        self.ngroups = (self.blocks + self.bpg - 1) // self.bpg
        self._mod_ib: set[int] = set()
        self._mod_bb: set[int] = set()

    def _desc(self, group: int) -> dict:
        off = self.BS + group * 32
        bb, ib, it = struct.unpack_from("<III", self.d, off)
        fb, fi, ud = struct.unpack_from("<HHH", self.d, off + 12)
        return {"off": off, "bb": bb, "ib": ib, "it": it,
                "fb": fb, "fi": fi, "ud": ud}

    def _inode_off(self, ino: int) -> int:
        group, idx = divmod(ino - 1, self.ipg)
        return self._desc(group)["it"] * self.BS + idx * self.inode_size

    def _inode(self, ino: int) -> dict:
        off = self._inode_off(ino)
        raw = self.d[off:off + self.inode_size]
        mode = struct.unpack_from("<H", raw, 0)[0]
        size = struct.unpack_from("<I", raw, 4)[0]
        if mode & 0o170000 == 0o100000:
            size |= struct.unpack_from("<I", raw, 108)[0] << 32
        return {"off": off, "mode": mode, "size": size,
                "links": struct.unpack_from("<H", raw, 26)[0],
                "acl": struct.unpack_from("<I", raw, 104)[0],
                "raw": raw}

    def _extents(self, ino: int) -> list[tuple[int, int, int]]:
        raw = self._inode(ino)["raw"]
        magic, entries, _max, depth = struct.unpack_from("<HHHH", raw, 40)
        if magic != 0xF30A or depth != 0:
            raise ValueError("vendor: 想定外のextent形式です")
        out = []
        for i in range(entries):
            logical, length, start_hi, start_lo = struct.unpack_from(
                "<IHHI", raw, 52 + i * 12)
            if length > 32768:  # uninitialized extent marker
                length -= 32768
            out.append((logical, length, (start_hi << 32) | start_lo))
        return sorted(out)

    def read_file(self, ino: int) -> bytes:
        size = self._inode(ino)["size"]
        out = bytearray()
        for _logical, length, start in self._extents(ino):
            for i in range(length):
                out += self.d[(start + i) * self.BS:(start + i + 1) * self.BS]
        return bytes(out[:size])

    def rewrite_file(self, ino: int, content: bytes) -> None:
        """Rewrite in place inside the existing extents, zero-padded."""
        extents = self._extents(ino)
        capacity = sum(length for _l, length, _s in extents) * self.BS
        if len(content) > capacity:
            raise ValueError("vendor: 書き換え先の容量が足りません")
        buf = content + b"\0" * (capacity - len(content))
        pos = 0
        for _logical, length, start in extents:
            for i in range(length):
                self.d[(start + i) * self.BS:(start + i + 1) * self.BS] = \
                    buf[pos:pos + self.BS]
                pos += self.BS
        off = self._inode_off(ino)
        struct.pack_into("<I", self.d, off + 4, len(content) & 0xFFFFFFFF)
        if self._inode(ino)["mode"] & 0o170000 == 0o100000:
            struct.pack_into("<I", self.d, off + 108,
                             (len(content) >> 32) & 0xFFFFFFFF)

    def _dir_entries(self, ino: int):
        for _logical, length, start in self._extents(ino):
            for i in range(length):
                blk, pos = start + i, 0
                while pos < self.BS:
                    eino, rec_len = struct.unpack_from(
                        "<IH", self.d, blk * self.BS + pos)
                    name_len = self.d[blk * self.BS + pos + 6]
                    name = bytes(self.d[blk * self.BS + pos + 8:
                                        blk * self.BS + pos + 8 + name_len]
                                 ).decode()
                    yield blk, pos, eino, rec_len, name
                    if rec_len == 0:
                        break
                    pos += rec_len

    def lookup(self, path: str) -> int:
        ino = 2
        for part in (p for p in path.split("/") if p):
            found = None
            for _blk, _pos, eino, _rec, name in self._dir_entries(ino):
                if eino and name == part:
                    found = eino
                    break
            if not found:
                raise ValueError(f"vendor: {path} がありません")
            ino = found
        return ino

    def exists(self, path: str) -> bool:
        try:
            self.lookup(path)
            return True
        except ValueError:
            return False

    def _unlink(self, parent_ino: int, name: str) -> int:
        prev = None
        for blk, pos, eino, rec_len, ename in self._dir_entries(parent_ino):
            if eino and ename == name:
                if pos == 0:
                    struct.pack_into("<I", self.d, blk * self.BS + pos, 0)
                else:
                    pblk, ppos, _pe, prec, _pn = prev
                    if pblk != blk:
                        raise ValueError("vendor: 想定外のディレクトリ形式です")
                    struct.pack_into("<H", self.d,
                                     pblk * self.BS + ppos + 4,
                                     prec + rec_len)
                return eino
            prev = (blk, pos, eino, rec_len, ename)
        raise ValueError(f"vendor: {name} がありません")

    def _clear_bit(self, bitmap_block: int, bit: int) -> None:
        off = bitmap_block * self.BS + bit // 8
        if not (self.d[off] >> (bit % 8)) & 1:
            raise ValueError("vendor: bitmapの状態が想定と違います")
        self.d[off] &= ~(1 << (bit % 8))

    def _desc_add(self, group: int, fb: int = 0, fi: int = 0,
                  ud: int = 0) -> None:
        desc = self._desc(group)
        struct.pack_into("<HHH", self.d, desc["off"] + 12,
                         desc["fb"] + fb, desc["fi"] + fi,
                         desc["ud"] + ud)

    def _free_inode(self, ino: int) -> None:
        info = self._inode(ino)
        if info["acl"]:
            raise ValueError("vendor: 想定外のxattr形式です")
        for _logical, length, start in self._extents(ino):
            for i in range(length):
                blk = start + i
                group = blk // self.bpg
                self._clear_bit(self._desc(group)["bb"], blk % self.bpg)
                self._mod_bb.add(group)
                self._desc_add(group, fb=1)
        group = (ino - 1) // self.ipg
        self._clear_bit(self._desc(group)["ib"], (ino - 1) % self.ipg)
        self._mod_ib.add(group)
        self._desc_add(group, fi=1)
        if info["mode"] & 0o170000 == 0o040000:
            self._desc_add(group, ud=-1)
        struct.pack_into("<I", self.d, info["off"] + 20,
                         _VENDOR_FIXED_TIME)  # i_dtime
        struct.pack_into("<H", self.d, info["off"] + 26, 0)  # i_links

    def remove_tree(self, root: str) -> int:
        """Remove a file/dir tree bottom-up; returns entries removed."""
        acc: list[str] = []

        def collect(path: str) -> None:
            acc.append(path)
            ino = self.lookup(path)
            if self._inode(ino)["mode"] & 0o170000 == 0o040000:
                for _b, _p, eino, _r, name in self._dir_entries(ino):
                    if eino and name not in (".", ".."):
                        collect(path + "/" + name)

        collect(root)
        for path in sorted(acc, key=lambda p: -p.count("/")):
            parent, name = path.rsplit("/", 1)
            parent_ino = self.lookup(parent)
            ino = self._unlink(parent_ino, name)
            is_dir = self._inode(ino)["mode"] & 0o170000 == 0o040000
            self._free_inode(ino)
            if is_dir:
                poff = self._inode_off(parent_ino)
                links = struct.unpack_from("<H", self.d, poff + 26)[0]
                struct.pack_into("<H", self.d, poff + 26, links - 1)
        return len(acc)

    def finish_deletions(self) -> None:
        # libext2fs writes bitmaps with padding bits set.
        for group in self._mod_ib:
            base = self._desc(group)["ib"] * self.BS
            for bit in range(self.ipg, self.BS * 8):
                self.d[base + bit // 8] |= 1 << (bit % 8)
        for group in self._mod_bb:
            in_group = min(self.bpg, self.blocks - group * self.bpg)
            base = self._desc(group)["bb"] * self.BS
            for bit in range(in_group, self.BS * 8):
                self.d[base + bit // 8] |= 1 << (bit % 8)
        free_blocks = sum(self._desc(g)["fb"] for g in range(self.ngroups))
        free_inodes = sum(self._desc(g)["fi"] for g in range(self.ngroups))
        struct.pack_into("<I", self.d, 1024 + 12, free_blocks)
        struct.pack_into("<I", self.d, 1024 + 16, free_inodes)
        struct.pack_into("<I", self.d, 1024 + 48, _VENDOR_FIXED_TIME)
        struct.pack_into("<Q", self.d, 1024 + 376,
                         _VENDOR_KBYTES_WRITTEN)
        for group in range(self.ngroups):
            off = self.BS + group * 32
            desc = bytearray(self.d[off:off + 32])
            crc = _crc16(0xFFFF, self.uuid)
            crc = _crc16(crc, struct.pack("<I", group))
            crc = _crc16(crc, bytes(desc[:30]))
            struct.pack_into("<H", self.d, off + 30, crc)

    def set_selinux_label(self, ino: int, value: str) -> None:
        off = self._inode_off(ino)
        raw = self.d[off:off + self.inode_size]
        extra = struct.unpack_from("<H", raw, 128)[0]
        hdr = 128 + extra
        if struct.unpack_from("<I", raw, hdr)[0] != 0xEA020000:
            raise ValueError("vendor: 想定外のxattr形式です")
        eoff = hdr + 4
        name_len, name_idx = raw[eoff], raw[eoff + 1]
        if name_idx != 6 or bytes(
                raw[eoff + 16:eoff + 16 + name_len]) != b"selinux":
            raise ValueError("vendor: 想定外のxattr形式です")
        entries_end = eoff + 16 + ((name_len + 3) & ~3)
        if bytes(raw[entries_end:entries_end + 16]) != b"\0" * 16:
            raise ValueError("vendor: 想定外のxattr形式です")
        val = value.encode()
        voff = (self.inode_size - len(val)) & ~3
        if voff < entries_end + 16:
            raise ValueError("vendor: xattrの容量が足りません")
        for i in range(entries_end, self.inode_size):
            self.d[off + i] = 0
        self.d[off + voff:off + voff + len(val)] = val
        struct.pack_into("<H", self.d, off + eoff + 2, voff - eoff)
        struct.pack_into("<I", self.d, off + eoff + 8, len(val))


def _vendor_fstab(text: str) -> str:
    old = ",forcefdeorfbe=/dev/block/platform/bootdevice/by-name/metadata"
    if old in text:
        if text.count(old) != 1:
            raise ValueError("vendor: fstabの形式が想定と違います")
        text = text.replace(old, ",formattable")
    if "forcefdeorfbe" in text or ",formattable" not in text:
        raise ValueError("vendor: fstabの形式が想定と違います")
    return text


def _vendor_init_rc(content: bytes) -> bytes:
    # The setprop line an earlier stage added is dead (SELinux
    # denies it; crypto state comes from system build.prop).
    content = content.replace(b"    setprop ro.crypto.type none\n", b"", 1)
    if b"mount_all /vendor/etc/fstab.mt8168" not in content:
        raise ValueError("vendor: init.rcの形式が想定と違います")
    return content


def _vendor_handheld_xml(text: str) -> str:
    for feat in ("android.hardware.camera",
                 "android.hardware.sensor.compass",
                 "android.hardware.telephony"):
        text = re.sub(r"[ \t]*<feature name=\"" + re.escape(feat)
                      + r"\"\s*/>\n", "", text)
    return text


def _vendor_camera_xml(text: str) -> str:
    return re.sub(r"[ \t]*<feature [^>]*/>\n", "", text)


def _vendor_build_prop(text: str) -> str:
    for old, new in (
            ("ro.product.board=PixelTouch Next",
             "ro.product.board=Mefes vanilla"),
            ("ro.product.vendor.manufacturer=Google",
             "ro.product.vendor.manufacturer=Mefes"),
            ("ro.product.vendor.model=PixelTouch Next",
             "ro.product.vendor.model=Mefes vanilla"),
            ("ro.product.vendor.brand=google",
             "ro.product.vendor.brand=Mefes")):
        if old + "\n" in text:
            text = text.replace(old + "\n", new + "\n", 1)
        if new + "\n" not in text:
            raise ValueError("vendor: build.propの形式が想定と違います")
    return text


def _transform_vendor(data: bytearray) -> None:
    fs = _VendorExt4(data)

    def edit_text(path: str, fn) -> None:
        ino = fs.lookup(path)
        fs.rewrite_file(ino, fn(fs.read_file(ino).decode()).encode())

    # userdata must not be force-encrypted (Mefes runs unencrypted).
    edit_text("/etc/fstab.mt8168", _vendor_fstab)
    ino = fs.lookup("/etc/init/hw/init.mt8168.rc")
    fs.rewrite_file(ino, _vendor_init_rc(fs.read_file(ino)))
    # Feature declarations for hardware this device does not have.
    edit_text("/etc/permissions/handheld_core_hardware.xml",
              _vendor_handheld_xml)
    edit_text("/etc/permissions/android.hardware.camera.xml",
              _vendor_camera_xml)
    edit_text("/build.prop", _vendor_build_prop)
    for path, append in _VENDOR_SELINUX_APPENDS.items():
        ino = fs.lookup(path)
        content = fs.read_file(ino)
        if append not in content:
            if not content.endswith(b"\n"):
                raise ValueError("vendor: SELinuxファイルの形式が想定と違います")
            content += append
        fs.rewrite_file(ino, content)
    removed = 0
    for root in _VENDOR_REMOVE_ROOTS:
        if fs.exists(root):
            removed += fs.remove_tree(root)
    if removed:
        fs.finish_deletions()
    for path in ("/lib/libpq_cust.so", "/lib64/libpq_cust.so"):
        fs.set_selinux_label(fs.lookup(path),
                             "u:object_r:same_process_hal_file:s0")


def apply_vendor_patch(src: Path, dest: Path) -> Path:
    """Generate the Mefes vendor from an extracted vendor image.

    The proprietary vendor content comes from the official
    PixelTouch package or the user's own device and is never
    redistributed by Mefes; only the transformation
    rules above are distributed.  Unknown base SHA -> refuse.
    The result is kept only on an exact target SHA-256 match.
    """
    data = bytearray(Path(src).read_bytes())
    if (len(data) != VENDOR_IMAGE_SIZE
            or hashlib.sha256(bytes(data)).hexdigest()
            not in VENDOR_BASE_SHA256):
        raise ValueError("vendor: 想定外の素イメージのためパッチを適用できません")
    _transform_vendor(data)
    if hashlib.sha256(bytes(data)).hexdigest() != VENDOR_TARGET_SHA256:
        raise ValueError("vendor: パッチ後のSHA-256が一致しないため破棄しました")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + f".{os.getpid()}.part")
    tmp.write_bytes(bytes(data))
    tmp.replace(dest)
    return dest

def extracted_image_path(img: ImageEntry, cache_dir: Path) -> Path:
    return Path(cache_dir) / "extracted" / Path(img.file).name


# ------------------------------------------------- PixelTouch fetch
# vendor/vbmeta are NOT distributed by Mefes.  Acquisition order
# (approved 2027-01-02): valid cache -> fetch only the two needed
# entries from the official PixelTouch v3.0.0 (EOS) Next package
# on GitHub Releases -> extract from the user's own device.
# The PixelTouch release is archived/EOS and may disappear; any
# fetch failure falls through to device extraction, never to a
# dead end and never to flashing unverified bytes.  Everything
# fetched is pinned by size + SHA-256 below and lands only in the
# per-user ROM cache (extracted/), outside the publish tree.
#
# vbmeta identity, verified 2027-01-02: the package vbmeta.img
# SHA-256 below is exactly the manifest vbmeta sha256 and its
# only accepted_extract_sha256, i.e. byte-identical to the stock
# vbmeta this installer already flashes with NO options (never
# --disable-verity/--disable-verification).  The package vendor
# SHA-256 is an approved conversion base (VENDOR_BASE_SHA256).
PIXELTOUCH_PACKAGE_URL = (
    "https://github.com/CPadPixelTouch/PixelTouch/releases/"
    "download/v3.0.0/"
    "PixelTouch_Next_pixeltouch_rabbithouse_v3.0.0-20261102.zip")
PIXELTOUCH_PACKAGE_SIZE = 1178485051
PIXELTOUCH_PACKAGE_SHA256 = (
    "e3661416999251953dce7ea825a3c55dad421022e1085aedbfb9b1eb98cdb530")
PIXELTOUCH_ENTRIES = {
    "vendor": {
        "entry": "Next/files/imgs/vendor.img",
        "size": 891289600,
        "compressed_size": 441502199,
        "sha256": ("208029f309340b447e08f7eee98fa4e5934be12414e"
                   "ac5757097bcb6026e0f05"),
    },
    "vbmeta": {
        "entry": "Next/files/imgs/vbmeta.img",
        "size": 11796480,
        "compressed_size": 16176,
        "sha256": ("575c93b64a8df94e952b28b493802edf6e9dc606420515"
                   "1d39bf2fbe1ef9544f"),
    },
}


class _RangeUnsupported(Exception):
    """Server ignored the Range header (200 instead of 206)."""


def _pixeltouch_compatible(img: ImageEntry, entries=None) -> bool:
    """True only if the pinned package entry matches this manifest.

    Checked before any network or status output, so a manifest the
    pinned EOS package does not match keeps the old device-only
    behaviour untouched.
    """
    entries = PIXELTOUCH_ENTRIES if entries is None else entries
    spec = entries.get(img.partition)
    if not spec or img.source != "device":
        return False
    if img.size != spec["size"]:
        return False
    accepted = [d.lower() for d in img.accepted_extract_sha256]
    if spec["sha256"].lower() not in accepted + [img.sha256.lower()]:
        return False
    if img.partition == "vendor" and \
            spec["sha256"].lower() not in VENDOR_BASE_SHA256 and \
            entries is PIXELTOUCH_ENTRIES:
        return False
    return True


def _http_open(opener, url, timeout, range_header=""):
    import urllib.request
    headers = {"User-Agent": "MefesTools/1.0"}
    if range_header:
        headers["Range"] = range_header
    req = urllib.request.Request(url, headers=headers)
    return opener(req, timeout=timeout)


def _resp_status(resp) -> int:
    status = getattr(resp, "status", None)
    if status is None and hasattr(resp, "getcode"):
        status = resp.getcode()
    return int(status or 200)


def _range_get(opener, url, start, end, timeout, stats,
               package_size, sink=None):
    """GET bytes start..end inclusive; stream to sink or return bytes.

    Redirects are followed by the opener (GitHub release assets
    redirect to signed storage); the final URL is not pinned, the
    bytes are, by the SHA-256 checks after this.  A 200 answer
    means Range was ignored: raise _RangeUnsupported without
    reading the body, so the caller can do one deliberate full
    download instead of silently eating 1.18 GB here.
    """
    resp = _http_open(opener, url, timeout,
                      range_header=f"bytes={start}-{end}")
    with resp:
        status = _resp_status(resp)
        if status == 200:
            raise _RangeUnsupported(f"range ignored for {start}-{end}")
        if status != 206:
            raise ValueError(f"HTTP {status} for range {start}-{end}")
        content_range = ""
        try:
            content_range = resp.headers.get("Content-Range") or ""
        except Exception:
            pass
        if content_range:
            m = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+|\*)",
                             content_range.strip())
            if not m or int(m.group(1)) != start \
                    or int(m.group(2)) != end \
                    or (m.group(3) != "*"
                        and int(m.group(3)) != package_size):
                raise ValueError(
                    f"Content-Range不一致: {content_range}")
        want = end - start + 1
        got = 0
        chunks = []
        while got < want:
            buf = resp.read(min(1024 * 1024, want - got))
            if not buf:
                break
            got += len(buf)
            if stats is not None:
                stats["transferred"] = stats.get("transferred", 0) + len(buf)
            if sink is not None:
                sink(buf)
            else:
                chunks.append(buf)
        if got != want:
            raise ValueError(
                f"転送が途中で切れました ({got}/{want} bytes)")
        return b"".join(chunks)


def _zip_central_directory(opener, url, package_size, timeout, stats):
    """Locate zip entries via tail + central-directory range GETs."""
    tail_len = min(package_size, 65557)  # EOCD (22) + max comment
    tail = _range_get(opener, url, package_size - tail_len,
                      package_size - 1, timeout, stats, package_size)
    eocd = None
    pos = len(tail)
    while True:
        pos = tail.rfind(b"PK\x05\x06", 0, pos)
        if pos < 0:
            break
        if pos + 22 <= len(tail):
            comment_len = struct.unpack_from("<H", tail, pos + 20)[0]
            if pos + 22 + comment_len == len(tail):
                eocd = pos
                break
    if eocd is None:
        raise ValueError("zipの終端情報が見つかりません")
    (_sig, _disk, _cd_disk, _count_disk, count, cd_size,
     cd_offset, _comment) = struct.unpack_from("<IHHHHIIH", tail, eocd)
    if cd_offset + cd_size > package_size - tail_len + eocd:
        raise ValueError("zipの目次位置が想定と違います")
    cd = _range_get(opener, url, cd_offset, cd_offset + cd_size - 1,
                    timeout, stats, package_size)
    entries = {}
    off = 0
    for _ in range(count):
        if off + 46 > len(cd) or cd[off:off + 4] != b"PK\x01\x02":
            raise ValueError("zipの目次形式が想定と違います")
        fields = struct.unpack_from("<IHHHHHHIIIHHHHHII", cd, off)
        (_sig, _made, _need, _flags, method, _mtime, _mdate, _crc,
         comp_size, raw_size, name_len, extra_len, comment_len,
         _disk_no, _int_attr, _ext_attr, local_offset) = fields
        name = cd[off + 46:off + 46 + name_len].decode(
            "utf-8", "replace")
        entries[name] = {
            "method": method, "compressed_size": comp_size,
            "size": raw_size, "local_offset": local_offset,
        }
        off += 46 + name_len + extra_len + comment_len
    return entries


def _write_fetched_entry(img, spec, cache_dir, write_chunks) -> Path:
    """Run write_chunks(sink) into extracted/, SHA-gate, atomic keep."""
    dest = extracted_image_path(img, Path(cache_dir))
    dest.parent.mkdir(parents=True, exist_ok=True)
    if _file_matches(dest, spec["sha256"], spec["size"]):
        return dest
    tmp = dest.with_suffix(dest.suffix + f".{os.getpid()}.part")
    digest = hashlib.sha256()
    written = [0]

    def sink(buf):
        fh.write(buf)
        digest.update(buf)
        written[0] += len(buf)

    try:
        with tmp.open("wb") as fh:
            write_chunks(sink)
        if written[0] != spec["size"] \
                or digest.hexdigest() != spec["sha256"].lower():
            raise ValueError(
                f"{img.partition}: 取得したイメージのSHA-256が"
                f"想定と違うため破棄しました ({digest.hexdigest()})")
        tmp.replace(dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return dest


def _fetch_pixeltouch_range(imgs, cache_dir, opener, url,
                            package_size, entries, progress, status,
                            timeout, stats):
    import zlib
    directory = _zip_central_directory(
        opener, url, package_size, timeout, stats)
    total_comp = sum(entries[i.partition]["compressed_size"]
                     for i in imgs)
    done_comp = [0]
    last_pct = [-1]

    def note(partition, raw_done, raw_size, comp_done):
        if progress:
            progress(partition, raw_done, raw_size, "取得")
        if status and total_comp:
            pct = int(100 * comp_done / total_comp)
            if pct != last_pct[0]:
                last_pct[0] = pct
                status(f"{'/'.join(i.partition for i in imgs)}を"
                       f"取得しています… {pct}%")

    got = {}
    for img in imgs:
        spec = entries[img.partition]
        dest = extracted_image_path(img, Path(cache_dir))
        if _file_matches(dest, spec["sha256"], spec["size"]):
            done_comp[0] += spec["compressed_size"]
            got[img.partition] = dest
            continue
        info = directory.get(spec["entry"])
        if info is None:
            raise ValueError(f"zip内に{spec['entry']}がありません")
        if info["size"] != spec["size"] \
                or info["compressed_size"] != spec["compressed_size"] \
                or info["method"] not in (0, 8):
            raise ValueError(
                f"{img.partition}: zip内のサイズ/形式が想定と違います")
        header = _range_get(opener, url, info["local_offset"],
                            info["local_offset"] + 29, timeout, stats,
                            package_size)
        if header[:4] != b"PK\x03\x04":
            raise ValueError(f"{img.partition}: zip形式が想定と違います")
        (_sig, _need, _flags, method, _mtime, _mdate, _crc,
         _comp, _raw, name_len, extra_len) = struct.unpack(
            "<IHHHHHIIIHH", header)
        name_at = info["local_offset"] + 30
        name = _range_get(opener, url, name_at,
                          name_at + name_len - 1, timeout, stats,
                          package_size).decode("utf-8", "replace")
        if name != spec["entry"] or method != info["method"]:
            raise ValueError(f"{img.partition}: zip内の名前が違います")
        data_at = name_at + name_len + extra_len
        data_end = data_at + spec["compressed_size"] - 1
        if data_end >= package_size:
            raise ValueError(f"{img.partition}: zip内の位置が違います")
        raw_done = [0]
        comp_done = [0]

        def write_chunks(sink, img=img, spec=spec, method=method,
                         data_at=data_at, data_end=data_end,
                         raw_done=raw_done, comp_done=comp_done):
            inflater = zlib.decompressobj(-15) if method == 8 else None

            def feed(buf):
                comp_done[0] += len(buf)
                out = inflater.decompress(buf) if inflater else buf
                if out:
                    raw_done[0] += len(out)
                    sink(out)
                note(img.partition, raw_done[0], spec["size"],
                     done_comp[0] + comp_done[0])

            _range_get(opener, url, data_at, data_end, timeout, stats,
                       package_size, sink=feed)
            if inflater is not None:
                tail = inflater.flush()
                if tail:
                    raw_done[0] += len(tail)
                    sink(tail)
                if not inflater.eof or inflater.unused_data:
                    raise ValueError(
                        f"{img.partition}: 展開が完了しませんでした")

        got[img.partition] = _write_fetched_entry(
            img, spec, cache_dir, write_chunks)
        done_comp[0] += spec["compressed_size"]
        note(img.partition, spec["size"], spec["size"], done_comp[0])
    if stats is not None:
        stats["range"] = True
    return got


def _fetch_pixeltouch_full(imgs, cache_dir, opener, url, package_size,
                           package_sha256, entries, progress, status,
                           timeout, stats):
    """Range refused: one full package download, extract 2 entries,
    delete the package.  Package size + SHA-256 are pinned too."""
    import zipfile
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    tmp = cache_dir / f"pixeltouch-package.{os.getpid()}.part"
    names = "/".join(i.partition for i in imgs)
    try:
        resp = _http_open(opener, url, timeout)
        with resp, tmp.open("wb") as fh:
            if _resp_status(resp) != 200:
                raise ValueError(f"HTTP {_resp_status(resp)}")
            done = 0
            last_pct = -1
            while True:
                buf = resp.read(1024 * 1024)
                if not buf:
                    break
                fh.write(buf)
                done += len(buf)
                if stats is not None:
                    stats["transferred"] = \
                        stats.get("transferred", 0) + len(buf)
                if progress:
                    progress(imgs[0].partition, done, package_size,
                             "取得")
                if status and package_size:
                    pct = int(100 * done / package_size)
                    if pct != last_pct:
                        last_pct = pct
                        status(f"{names}を取得しています… {pct}%")
        if tmp.stat().st_size != package_size \
                or sha256_file(tmp) != package_sha256.lower():
            raise ValueError(
                "PixelTouchパッケージのSHA-256が想定と違うため"
                "破棄しました")
        got = {}
        with zipfile.ZipFile(tmp) as zf:
            for img in imgs:
                spec = entries[img.partition]
                info = zf.getinfo(spec["entry"])
                if info.file_size != spec["size"] \
                        or info.compress_size != spec["compressed_size"]:
                    raise ValueError(
                        f"{img.partition}: zip内のサイズが想定と違います")

                def write_chunks(sink, img=img, spec=spec, zf=zf):
                    done = 0
                    with zf.open(spec["entry"]) as src:
                        while True:
                            buf = src.read(1024 * 1024)
                            if not buf:
                                break
                            done += len(buf)
                            sink(buf)
                            if progress:
                                progress(img.partition, done,
                                         spec["size"], "取得")

                got[img.partition] = _write_fetched_entry(
                    img, spec, cache_dir, write_chunks)
        if stats is not None:
            stats["range"] = False
        return got
    finally:
        tmp.unlink(missing_ok=True)


def fetch_pixeltouch_images(imgs, cache_dir, progress=None,
                            status=None, opener=None, timeout=60,
                            url=None, entries=None,
                            package_size=None, package_sha256=None,
                            stats=None) -> dict[str, Path]:
    """Fetch vendor/vbmeta entries from the PixelTouch EOS package.

    Range-fetch only the needed zip entries; if the server ignores
    Range, fall back to one pinned full-package download.  Raises
    on any mismatch; callers fall through to device extraction.
    Returned paths are the extracted/ cache copies (vendor still
    needs resolve_image's local conversion + target SHA gate).
    """
    import urllib.request
    entries = PIXELTOUCH_ENTRIES if entries is None else entries
    url = PIXELTOUCH_PACKAGE_URL if url is None else url
    package_size = (PIXELTOUCH_PACKAGE_SIZE if package_size is None
                    else package_size)
    package_sha256 = (PIXELTOUCH_PACKAGE_SHA256
                      if package_sha256 is None else package_sha256)
    opener = opener or urllib.request.urlopen
    imgs = [i for i in imgs if _pixeltouch_compatible(i, entries)]
    if not imgs:
        raise ValueError("PixelTouch取得の対象がありません")
    # Valid cache first: no network at all when already present.
    if all(_file_matches(extracted_image_path(i, Path(cache_dir)),
                         entries[i.partition]["sha256"],
                         entries[i.partition]["size"]) for i in imgs):
        return {i.partition: extracted_image_path(i, Path(cache_dir))
                for i in imgs}
    if status:
        status(f"{'/'.join(i.partition for i in imgs)}を"
               "取得しています… 0%")
    try:
        return _fetch_pixeltouch_range(
            imgs, cache_dir, opener, url, package_size, entries,
            progress, status, timeout, stats)
    except _RangeUnsupported:
        return _fetch_pixeltouch_full(
            imgs, cache_dir, opener, url, package_size,
            package_sha256, entries, progress, status, timeout, stats)


def _try_pixeltouch_fetch(manifest, missing, resolved, base_dir,
                          cache_dir, progress, say, opener=None,
                          entries=None, url=None, package_size=None,
                          package_sha256=None):
    """Cache-miss step 2 of 3.  Returns partitions now resolved.

    Silent no-op when the pinned package does not match this
    manifest; on fetch/resolve failure, says so on screen and
    returns what it got (possibly nothing) so the caller proceeds
    to device extraction for the rest.
    """
    targets = [i for i in missing
               if _pixeltouch_compatible(i, entries)]
    if not targets:
        return set()
    try:
        fetch_pixeltouch_images(
            targets, cache_dir, progress=progress, status=say,
            opener=opener, url=url, entries=entries,
            package_size=package_size, package_sha256=package_sha256)
    except Exception:
        say("PixelTouch公式から取得できませんでした。"
            "端末から取り出します…")
        return set()
    done = set()
    for img in targets:
        try:
            resolved[img.partition] = resolve_image(
                manifest, img, base_dir, cache_dir, progress=progress)
            done.add(img.partition)
        except Exception:
            say("PixelTouch公式から取得できませんでした。"
                "端末から取り出します…")
    return done


def resolve_image(manifest: Manifest, img: ImageEntry, base_dir: Path,
                  cache_dir: Path, fetch: bool = False,
                  progress=None) -> Path:
    """Bundled (SHA match) > cache (SHA match) > release download.

    Device-source images (vendor/vbmeta) are never in a Mefes
    release: only a bundled copy or an exact-match cached copy
    (PixelTouch fetch or device extraction, see
    ensure_device_images) is accepted. A known pre-patch vendor
    base is converted locally; unknown bytes are never returned
    for flashing.
    """
    bundled = Path(base_dir) / img.file
    if _file_matches(bundled, img.sha256, img.size,
                     progress=progress, partition=img.partition):
        return bundled
    cache_dir = Path(cache_dir)
    cached = (extracted_image_path(img, cache_dir)
              if img.source == "device" else cache_dir / Path(img.file).name)
    if _file_matches(cached, img.sha256, img.size,
                     progress=progress, partition=img.partition):
        return cached
    if img.source == "device":
        patched = cache_dir / Path(img.file).name
        if _file_matches(patched, img.sha256, img.size,
                         progress=progress, partition=img.partition):
            return patched
    if img.source == "release":
        if fetch:
            return download_image(manifest, img, cache_dir, progress=progress)
        raise FileNotFoundError(
            f"{img.partition}: まだ取得していません (Releaseからダウンロードします)")
    if img.source == "device":
        if cached.is_file():
            digest = sha256_file(
                cached,
                progress=(lambda d, t: progress(
                    img.partition, d, t, "確認")) if progress else None)
            if digest in [d.lower() for d in img.accepted_extract_sha256]:
                if img.partition == "vendor":
                    patched = cache_dir / Path(img.file).name
                    apply_vendor_patch(cached, patched)
                    if _file_matches(patched, img.sha256, img.size,
                                     progress=progress,
                                     partition=img.partition):
                        return patched
                    raise ValueError(
                        "vendor: パッチ後のSHA-256がmanifestと一致しません")
                raise ValueError(
                    f"{img.partition}: 端末から取り出した素のイメージです。"
                    "Mefes用パッチ適用が未完了のため、このままでは焼けません")
            # Corrupt / unknown extraction (e.g. CRLF-mangled by an
            # old build): drop it so the next verify re-extracts
            # instead of failing on the same cache forever.
            cached.unlink(missing_ok=True)
            raise ValueError(
                f"{img.partition}: 取り出したイメージのSHA-256が想定と"
                "違います。壊れたキャッシュを消したので、もう一度"
                "「ファイルを確認する」を押してください。繰り返す場合は"
                "端末のバージョンが対応外の可能性があります"
                f" ({digest})")
        raise FileNotFoundError(
            f"{img.partition}: まだありません。"
            "「ファイルを確認する」を押すと、PixelTouch公式から"
            "取得します。取得できない場合は端末から自動で取り出します"
            "（取り出しにはroot化済みかリカバリ状態が必要です）")
    raise FileNotFoundError(f"{img.partition}: ファイルがありません ({bundled})")


def resolve_images(manifest: Manifest, base_dir: Path, cache_dir: Path,
                   fetch: bool = False, progress=None) -> dict[str, Path]:
    return {img.partition: resolve_image(manifest, img, base_dir, cache_dir,
                                         fetch=fetch, progress=progress)
            for img in manifest.images}


def extract_device_image(adb: str, img: ImageEntry, cache_dir: Path,
                         serial: str = "", popen=None,
                         progress=None, methods=("direct", "su")) -> Path:
    """Extract vendor/vbmeta from the user's own device via adb.

    Read-only on the device (dd from by-name).  Plain shell cannot
    read block devices, so this tries, in order: direct dd (recovery
    / adb root), then Magisk `su -c dd` (rooted Mefes; the device may
    show a Magisk permission prompt).

    The transfer is chunked (64 MiB dd skip/count slices, each slice
    retried): a single 850 MiB exec-out stream was observed on a real
    device to end early with rc=0 (504059392 of 891289600 bytes), so
    a short slice is re-fetched instead of failing the whole image.
    Extra trailing padding beyond the manifest size is truncated.

    The dd output is base64-encoded on the device: recovery adbd
    was observed on a real device (2027-01-01) to expand LF to
    CRLF in the exec-out stream, shifting the image and changing
    its SHA-256 (vbmeta 599209ab... instead of 575c93b6...).
    Base64 text is immune to that conversion.
    """
    dest = extracted_image_path(img, Path(cache_dir))
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + f".{os.getpid()}.part")
    popen = popen or hidden_process.popen
    mib = 1048576
    chunk_mib = 64

    def fetch(shell_cmd: str, want: int) -> tuple[bytes, int, str]:
        cmd = _adb_cmd(adb, serial, "exec-out", shell_cmd)
        proc = popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        # communicate() drains both pipes (no stderr deadlock) and a
        # timeout keeps a hung device / ignored Magisk prompt from
        # blocking verify forever.  64MiB over slow USB gets minutes.
        try:
            raw, err_b = proc.communicate(timeout=300)
        except subprocess.TimeoutExpired:
            proc.kill()
            raw, err_b = proc.communicate()
            return b"", 1, "転送がタイムアウトしました"
        err = (err_b or b"").decode("utf-8", "replace")
        rc = proc.returncode
        try:
            data = base64.b64decode(b"".join(raw.split()), validate=True)
        except (binascii.Error, ValueError):
            return b"", rc or 1, err.strip() or "base64 decode failed"
        return data[:want] if want else data, rc, err.strip()

    last = ""
    for method in methods:
        def dd_cmd(skip_mib: int, count_mib: int) -> str:
            # Recovery toybox dd prints its record summary; without the
            # redirect it lands in the image stream (+95 bytes on boot).
            dd = (f"dd if=/dev/block/by-name/{img.partition} "
                  f"bs={mib} skip={skip_mib} count={count_mib} "
                  "2>/dev/null | base64")
            return dd if method == "direct" else f"su -c '{dd}'"

        if not img.size:
            data, rc, err = fetch(dd_cmd(0, 0).replace(" count=0", ""), 0)
            if rc == 0 and data:
                tmp.write_bytes(data)
                tmp.replace(dest)
                return dest
            last = f"rc={rc}, {len(data)} bytes" + (f", {err}" if err else "")
            continue

        written = 0
        ok = True
        with tmp.open("wb") as fh:
            offset = 0
            while offset < img.size:
                want = min(chunk_mib * mib, img.size - offset)
                count_mib = -(-want // mib)
                got = b""
                for attempt in range(4):
                    got, rc, err = fetch(dd_cmd(offset // mib, count_mib),
                                         want)
                    if rc == 0 and len(got) == want:
                        break
                    last = (f"rc={rc}, {offset + len(got)}/{img.size} bytes"
                            + (f", {err}" if err else ""))
                    got = b""
                    if offset == 0 and rc != 0 and attempt >= 1:
                        break  # no permission: next method
                    if attempt < 3:
                        time.sleep(2 * (attempt + 1))
                if len(got) != want:
                    ok = False
                    break
                fh.write(got)
                written += len(got)
                offset += want
                if progress:
                    progress(img.partition, written, img.size, "取り出し")
        if ok and written == img.size:
            tmp.replace(dest)
            return dest
    tmp.unlink(missing_ok=True)
    if "bytes" in last and not last.startswith("rc=0, 0/"):
        raise ValueError(
            f"{img.partition}の転送が途中で切れました ({last})")
    raise ValueError(
        f"{img.partition}を読み取れませんでした ({last})")

def _extract_failure_message(names: str, error: Exception) -> str:
    """One short next action, matched to why extraction failed."""
    text = str(error)
    if "途中で切れ" in text:
        return (f"{names}の転送が途中で切れました。USBポートか"
                "ケーブルを変えて、もう一度「ファイルを確認する」を"
                f"押してください。({text})")
    if "SHA-256が想定と違います" in text:
        return (f"{names}の取り出し結果が想定と違いました。"
                "もう一度「ファイルを確認する」を押してください。"
                "繰り返す場合は端末のバージョンが対応外の可能性が"
                f"あります。({text})")
    if "読み取れません" in text:
        return (f"{names}を読み取れませんでした。端末画面で許可が"
                "出ていたら許可して、もう一度「ファイルを確認する」を"
                f"押してください。({text})")
    return f"{names}を取り出せませんでした。({text})"


def ensure_device_image(manifest: Manifest, img: ImageEntry,
                        base_dir: Path, cache_dir: Path,
                        adb: str = "", serial: str = "",
                        progress=None, popen=None, status=None,
                        pixeltouch_opener=None, pixeltouch_entries=None,
                        pixeltouch_url=None,
                        pixeltouch_package_size=None,
                        pixeltouch_package_sha256=None) -> Path:
    """Resolve a device-source image in acquisition order: valid
    cache -> PixelTouch official package fetch -> extraction from
    the connected device.  vendor/vbmeta are not distributed by
    Mefes; resolve_image SHA-checks / vendor-patches as usual.
    """
    try:
        return resolve_image(manifest, img, base_dir, cache_dir,
                             progress=progress)
    except (FileNotFoundError, ValueError):
        pass
    resolved: dict[str, Path] = {}
    done = _try_pixeltouch_fetch(
        manifest, [img], resolved, base_dir, cache_dir, progress,
        status or (lambda m: None), opener=pixeltouch_opener,
        entries=pixeltouch_entries, url=pixeltouch_url,
        package_size=pixeltouch_package_size,
        package_sha256=pixeltouch_package_sha256)
    if img.partition in done:
        return resolved[img.partition]
    if not adb or not serial:
        # Re-raise the resolve error (next action in its text).
        return resolve_image(manifest, img, base_dir, cache_dir,
                             progress=progress)
    extract_device_image(adb, img, cache_dir, serial=serial,
                         popen=popen, progress=progress)
    return resolve_image(manifest, img, base_dir, cache_dir,
                         progress=progress)


def _adb_state(adb, serial, runner=None):
    run = runner or (lambda cmd: _run(cmd))
    try:
        r = run([adb, "devices"])
        devices = dict(parse_adb_devices(r.stdout or ""))
    except Exception:
        return None
    if serial:
        return devices.get(serial)
    return next(iter(devices.values())) if len(devices) == 1 else None


def _wait_adb_state_early(adb, serial, want, timeout=180, runner=None,
                          sleep=None):
    sleep = sleep or time.sleep
    started = time.monotonic()
    slept = 0
    while max(time.monotonic() - started, slept) <= timeout:
        if _adb_state(adb, serial, runner=runner) in want:
            return True
        sleep(3)
        slept += 3
    return False


# Stock recovery entry by hand (Benesse FAQ factory-reset combo).
# The stock recovery is an eng build (ro.debuggable=1,
# ro.adb.secure=0, confirmed 2027-01-01): adbd starts by itself
# and `adb root` works, so extraction needs only the Google
# WinUSB driver on Windows -- no MediaTek VCOM driver, which
# HVCI blocks.  The one accident point is the factory-reset
# prompt on the device screen, hence the loud warning.
RECOVERY_GUIDE_JA = (
    "端末から取り出します。USBをつないだまま:\n"
    "1. 電源を切る\n"
    "2. 電源＋ホームを長押し\n"
    "3. ロゴが出たら電源だけ離す（ホームは押し続ける）\n"
    "4. 「システム復旧モードに入ります」と出たら、ホームを離して、"
    "もう一度長押し\n"
    "⚠【注意】「工場出荷状態に戻しますか？」が出ても、「はい」を"
    "選ばず、電源ボタンも押さず、そのまま待ってください"
    "（選ぶと初期化されます）")
RECOVERY_WAIT_SECONDS = 180


def _recovery_serial(adb, run, want_serial=""):
    """Serial of the device adb sees in recovery state, or "".

    Never guess between devices: with `want_serial` only that
    serial counts; without it, only a single recovery device
    counts.  Extracting from (or clearing the BCB on) another
    device must not happen.
    """
    try:
        r = run([adb, "devices"])
        rec = [serial for serial, state
               in parse_adb_devices(r.stdout or "")
               if state == "recovery"]
    except Exception:
        return ""
    if want_serial:
        return want_serial if want_serial in rec else ""
    return rec[0] if len(rec) == 1 else ""


def _extract_in_recovery(manifest, missing, resolved, base_dir,
                         cache_dir, adb, rec_serial, names, progress,
                         say, popen, run):
    """Extract in recovery, clear a dirty BCB, reboot to Android.

    Does not wait for boot completion: on stock the Android side
    may be unauthorized, so there is nothing to wait on.  The BCB
    clear (para first 2 KiB only, never erase para) and the reboot
    happen even when extraction fails, so the device is never
    left sitting in recovery.
    """
    error = None
    try:
        say(f"recoveryで{names}を取り出しています…")
        for img in missing:
            extract_device_image(adb, img, cache_dir,
                                 serial=rec_serial, popen=popen,
                                 progress=progress, methods=("direct",))
    except Exception as exc:
        error = exc
    say("通常起動へ戻します…")
    try:
        head = read_para_head(adb, rec_serial, runner=run)
        if bcb_is_dirty(head):
            clear_bcb(adb, rec_serial, lambda m: None, runner=run)
    except Exception:
        pass
    try:
        run(_adb_cmd(adb, rec_serial, "reboot"))
    except Exception:
        pass
    if error is not None:
        raise ValueError(_extract_failure_message(names, error))
    for img in missing:
        resolved[img.partition] = resolve_image(
            manifest, img, base_dir, cache_dir, progress=progress)
    return resolved


def _extract_via_manual_recovery(manifest, missing, resolved, base_dir,
                                 cache_dir, adb, names, progress, say,
                                 popen, run, sleep,
                                 recovery_wait=RECOVERY_WAIT_SECONDS):
    """Guide the user into recovery by hand (home + power).

    Returns the resolved dict, or None when no recovery adb
    appeared within `recovery_wait` seconds so the caller can
    fall back to the preloader path.  A device already in
    recovery is used at once, without showing the guide.
    """
    sleep = sleep or time.sleep
    rec_serial = _recovery_serial(adb, run)
    if not rec_serial:
        say(RECOVERY_GUIDE_JA)
        started = time.monotonic()
        slept = 0
        while (max(time.monotonic() - started, slept)
               < recovery_wait and not rec_serial):
            sleep(2)
            slept += 2
            rec_serial = _recovery_serial(adb, run)
    if not rec_serial:
        return None
    return _extract_in_recovery(
        manifest, missing, resolved, base_dir, cache_dir, adb,
        rec_serial, names, progress, say, popen, run)


def _extract_via_fastboot(manifest, missing, resolved, base_dir,
                          cache_dir, adb, fastboot, names, progress,
                          say, popen, run, sleep, bootseq_mod=None,
                          install_drivers=None,
                          driver_failure_hint="",
                          prompt="端末の電源を切って、USBをつないでください…",
                          replug_prompt=None, replug_after=45):
    """Extract vendor/vbmeta with no USB debugging authorization.

    Stock / first install: the user powers the device off and plugs
    USB; we watch for the preloader COM port (~3 s window) and send
    the bootseq FASTBOOT string until lk fastboot appears, then
    oem reboot-recovery and extract in recovery (root shell).
    lk has no fetch command, so fastboot itself cannot read the
    partitions.  After extraction we reboot to Android without
    waiting for boot completion (Android adb may be unauthorized).
    """
    sleep = sleep or time.sleep
    bs = bootseq_mod or bootseq

    def fastboot_serial():
        try:
            r = run([fastboot, "devices"])
            serials = parse_fastboot_devices(
                (r.stdout or "") + (r.stderr or ""))
            return serials[0] if serials else ""
        except Exception:
            return ""

    fb_serial = fastboot_serial()
    if not fb_serial:
        say(prompt)
        # Real elapsed time, not loop count: on Windows a slow port
        # scan once made "45 s" take many minutes of wall time while
        # the device sat on the charging screen.
        started = time.monotonic()
        waited = 0.0
        replug_said = False
        driver_tried = False
        while waited <= 180 and not fb_serial:
            ports = bs.find_preloader_ports()
            for port in ports:
                bs.send_fastboot(port)
            if (not ports and not driver_tried
                    and getattr(bs, "preloader_without_driver",
                                lambda: False)()):
                # Preloader device is present but no COM port is
                # bound (Windows, VCOM driver missing).  Do not stop
                # with "install the driver first": run the driver
                # install (UAC) right here, then keep watching.
                driver_tried = True
                if install_drivers is None:
                    raise ValueError(
                        "MediaTekドライバが当たっていません。"
                        "もう一度「ファイルを確認する」を押すと"
                        "ドライバ導入から自動で進めます。")
                say("MediaTekドライバを導入しています…"
                    "管理者権限の許可が出たら許可してください")
                # e.g. HVCI guidance: a bind failure must not end
                # with a bare "could not install".
                hint = (f"\n{driver_failure_hint}"
                        if driver_failure_hint else "")
                try:
                    installed = install_drivers()
                except ValueError:
                    # The callback already produced the user-facing
                    # reason (e.g. HVCI on, with guidance).
                    raise
                except Exception as exc:
                    raise ValueError(
                        "MediaTekドライバを導入できませんでした。"
                        "管理者権限の許可が出たら許可して、"
                        "もう一度「ファイルを確認する」を"
                        f"押してください。({exc}){hint}")
                if not installed:
                    raise ValueError(
                        "MediaTekドライバを導入できませんでした。"
                        "管理者権限の許可が出たら許可して、"
                        "もう一度「ファイルを確認する」を"
                        f"押してください。{hint}")
                # The ~3 s preloader window is long gone by now;
                # a replug re-creates it.  Restart the wait so the
                # user gets a full window after replugging.
                say("ドライバを導入しました。"
                    "USBを抜き差ししてください…")
                started = time.monotonic()
                waited = 0.0
                replug_said = True
                continue
            sleep(0.2)
            waited = time.monotonic() - started
            # Auto power-off with USB left plugged in catches the
            # preloader window during shutdown (confirmed on device
            # 2027-01-01), so do not ask for a replug up front: the
            # user replugging early can miss the window.  Only ask
            # once shutdown plus the window have had ample time.
            if (replug_prompt and not replug_said
                    and waited >= replug_after):
                say(replug_prompt)
                replug_said = True
            if int(waited) != int(waited - 0.2):
                fb_serial = fastboot_serial()
        if not fb_serial:
            raise ValueError(
                "端末がfastbootに入りませんでした。電源を切ってから"
                "USBをつなぎ直して、もう一度「ファイルを確認する」"
                "を押してください。")
    say("recoveryに飛ばします…")
    try:
        r = run([fastboot, "-s", fb_serial, "oem", "reboot-recovery"])
        if getattr(r, "returncode", 0) != 0:
            raise ValueError(
                "recoveryへ再起動できませんでした"
                f"(rc={r.returncode})。もう一度「ファイルを確認する」"
                "を押してください。")
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(
            "recoveryへ再起動できませんでした。もう一度「ファイル"
            f"を確認する」を押してください。({exc})")
    # Recovery adb serial: same hardware serial, state recovery.
    # Never extract from (or clear BCB on) another device: the
    # recovery serial must be the fastboot serial.
    rec_serial = ""
    started = time.monotonic()
    slept = 0
    while max(time.monotonic() - started, slept) <= 180 and not rec_serial:
        rec_serial = _recovery_serial(adb, run, fb_serial)
        if not rec_serial:
            sleep(3)
            slept += 3
    if not rec_serial:
        raise ValueError(
            "端末がrecoveryに入りませんでした。画面を確認して、"
            "もう一度「ファイルを確認する」を押してください。")
    return _extract_in_recovery(
        manifest, missing, resolved, base_dir, cache_dir, adb,
        rec_serial, names, progress, say, popen, run)


def ensure_device_images(manifest: Manifest, imgs, base_dir: Path,
                         cache_dir: Path, adb: str = "",
                         serial: str = "", device_mode: str = "",
                         mefes_version: str = "", progress=None,
                         status=None, popen=None, runner=None,
                         sleep=None, fastboot: str = "",
                         bootseq_mod=None,
                         install_drivers=None,
                         driver_failure_hint="",
                         recovery_wait=RECOVERY_WAIT_SECONDS,
                         pixeltouch_opener=None,
                         pixeltouch_entries=None, pixeltouch_url=None,
                         pixeltouch_package_size=None,
                         pixeltouch_package_sha256=None
                         ) -> dict[str, Path]:
    """Resolve vendor/vbmeta: valid cache -> PixelTouch official
    package fetch -> extraction from the device if still missing.

    Extraction always happens in recovery (root shell on
    TAB-A05-BA1, uid0/permissive confirmed 2026-12-31), then a
    dirty BCB is cleared (para first 2 KiB only, never erase
    para) and the device reboots back to Android.  How recovery
    is reached, in order:

    - No adb device (stock / first install): guide the user in
      by hand (power + home, RECOVERY_GUIDE_JA) and poll for
      recovery adb.  Stock recovery adbd needs only the Google
      WinUSB driver on Windows, so this avoids the MediaTek
      VCOM driver that HVCI blocks.  Only when no recovery adb
      appears within `recovery_wait` seconds do we fall back to
      the preloader FASTBOOT path (and only then can driver /
      HVCI guidance appear).
    - adb device in Android: `adb reboot recovery`.  USB
      debugging is already authorized, so neither the button
      combo nor the VCOM preloader path is needed; the old
      auto-power-off preloader route remains only as a fallback
      when the reboot command itself fails.  A device already
      running Mefes may answer Magisk su without a reboot; that
      is tried first only then.
    - Already in recovery / fastboot: extract / oem
      reboot-recovery directly, no guide.

    `status` receives short on-screen progress lines; failures
    raise with the next action in the text.
    """
    say = status or (lambda m: None)
    resolved: dict[str, Path] = {}
    missing = []
    for img in imgs:
        try:
            resolved[img.partition] = resolve_image(
                manifest, img, base_dir, cache_dir, progress=progress)
        except (FileNotFoundError, ValueError):
            # Missing, or a corrupt extraction cache (resolve_image
            # already dropped it): re-extract in this same verify.
            missing.append(img)
    if not missing:
        return resolved
    fetched = _try_pixeltouch_fetch(
        manifest, missing, resolved, base_dir, cache_dir, progress,
        say, opener=pixeltouch_opener, entries=pixeltouch_entries,
        url=pixeltouch_url, package_size=pixeltouch_package_size,
        package_sha256=pixeltouch_package_sha256)
    if fetched:
        missing = [i for i in missing
                   if i.partition not in fetched]
        if not missing:
            return resolved
    names = "/".join(i.partition for i in missing)
    run = runner or (lambda cmd: _run(cmd))
    if device_mode not in ("adb", "recovery"):
        if not adb:
            raise ValueError(
                f"{names}がまだありません。端末をUSBでつないで、"
                "もう一度「ファイルを確認する」を押してください。")
        if device_mode == "none":
            # No USB debugging (stock / first install): first
            # guide the user into recovery by hand (power +
            # home).  That needs no VCOM driver, so HVCI cannot
            # block it.  lk has no fastboot fetch command
            # (lk.img strings checked 2027-01-01), so even the
            # fallback extracts in recovery (root shell).
            got = _extract_via_manual_recovery(
                manifest, missing, resolved, base_dir, cache_dir,
                adb=adb, names=names, progress=progress, say=say,
                popen=popen, run=run, sleep=sleep,
                recovery_wait=recovery_wait)
            if got is not None:
                return got
            if not fastboot:
                raise ValueError(
                    "端末がrecoveryに入りませんでした。画面の手順を"
                    "もう一度試して、「ファイルを確認する」を押し"
                    "直してください。")
            # Fallback only now: preloader FASTBOOT entry, the
            # one path that can need the VCOM driver / HVCI
            # guidance.
            return _extract_via_fastboot(
                manifest, missing, resolved, base_dir, cache_dir,
                adb=adb, fastboot=fastboot, names=names,
                progress=progress, say=say, popen=popen, run=run,
                sleep=sleep, bootseq_mod=bootseq_mod,
                install_drivers=install_drivers,
                driver_failure_hint=driver_failure_hint,
                prompt="recoveryが見えませんでした。別の方法で試します。"
                       "端末の電源を切って、USBをつないでください…",
                replug_prompt="電池の画面のままなら、USBを抜き差し"
                              "してください…")
        # Already in fastboot (or ambiguous): no guide, go
        # straight to oem reboot-recovery / preloader watch.
        if not fastboot:
            raise ValueError(
                f"{names}がまだありません。端末をUSBでつないで、"
                "もう一度「ファイルを確認する」を押してください。")
        return _extract_via_fastboot(
            manifest, missing, resolved, base_dir, cache_dir,
            adb=adb, fastboot=fastboot, names=names,
            progress=progress, say=say, popen=popen, run=run,
            sleep=sleep, bootseq_mod=bootseq_mod,
            install_drivers=install_drivers,
            driver_failure_hint=driver_failure_hint)
    if not adb or not serial:
        raise ValueError(
            f"{names}がまだありません。端末をUSBでつないで、"
            "もう一度「ファイルを確認する」を押してください。")
    def extract_all(methods):
        for img in missing:
            extract_device_image(adb, img, cache_dir, serial=serial,
                                 popen=popen, progress=progress,
                                 methods=methods)

    def finish():
        for img in missing:
            resolved[img.partition] = resolve_image(
                manifest, img, base_dir, cache_dir, progress=progress)
        return resolved

    if device_mode == "adb" and mefes_version:
        # Already Mefes: Magisk su may work without a reboot.
        say("端末から取り出しています…")
        try:
            extract_all(("su",))
            return finish()
        except Exception:
            say("recoveryに飛ばします…")
    if device_mode == "adb":
        # USB debugging is already authorized, so rebooting
        # straight into recovery needs neither the button combo
        # nor the VCOM preloader path.  Only if that command
        # itself fails (device presumably still in Android) do
        # we power off and take the preloader path: USB stays
        # plugged in, the preloader port appears as the device
        # shuts down, and we are already watching, so the screen
        # first says to just wait; a replug is asked for only
        # after ample time without fastboot.
        say("recoveryに飛ばします…")
        try:
            run(_adb_cmd(adb, serial, "reboot", "recovery"))
        except Exception as exc:
            if fastboot:
                say("端末の電源を切ります…")
                try:
                    run(_adb_cmd(adb, serial, "reboot", "-p"))
                except Exception:
                    pass
                else:
                    return _extract_via_fastboot(
                        manifest, missing, resolved, base_dir,
                        cache_dir, adb=adb, fastboot=fastboot,
                        names=names, progress=progress, say=say,
                        popen=popen, run=run, sleep=sleep,
                        bootseq_mod=bootseq_mod,
                        install_drivers=install_drivers,
                        driver_failure_hint=driver_failure_hint,
                        prompt="そのまま待ってください…",
                        replug_prompt="電池の画面のままなら、USBを"
                                      "抜き差ししてください…")
            raise ValueError(
                "端末を再起動できませんでした。ケーブルを差し直して、"
                f"もう一度「ファイルを確認する」を押してください ({exc})")
        if not _wait_adb_state_early(adb, serial, ("recovery",),
                                     runner=runner, sleep=sleep):
            raise ValueError(
                "端末がリカバリに入りませんでした。画面を確認して、"
                "もう一度「ファイルを確認する」を押してください。")
    error = None
    try:
        say(f"recoveryで{names}を取り出しています…")
        extract_all(("direct",))
    except Exception as exc:
        error = exc
    # Always head back to Android, even on extraction failure.
    say("通常起動へ戻します…")
    try:
        head = read_para_head(adb, serial, runner=runner)
        if bcb_is_dirty(head):
            clear_bcb(adb, serial, lambda m: None, runner=runner)
    except Exception:
        pass
    try:
        run(_adb_cmd(adb, serial, "reboot"))
    except Exception:
        pass
    booted = wait_for_boot(adb, serial, emit=lambda m: None,
                           runner=runner, sleep=sleep)
    if error is not None:
        raise ValueError(_extract_failure_message(names, error))
    if not booted:
        raise ValueError(
            "取り出しは終わりましたが、通常起動を確認できませんでした。"
            "端末画面を確認して、起動したらもう一度「ファイルを確認"
            "する」を押してください。")
    return finish()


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
                  "SHA-256を照合、リカバリで純正bootを取り出して端末上でパッチし、bootだけ書き込みます。"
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
    return hidden_process.run(cmd, capture_output=True, text=True, timeout=timeout)


def find_tool(name: str, bundled_dir: Path | None = None) -> str | None:
    """Prefer a bundled platform-tools copy next to the installer."""
    if bundled_dir:
        for cand in (bundled_dir / name, bundled_dir / f"{name}.exe",
                     bundled_dir / "platform-tools" / name,
                     bundled_dir / "platform-tools" / f"{name}.exe"):
            if cand.is_file():
                return str(cand)
    return shutil.which(name)


_ADB_STATES = {"device", "recovery", "sideload", "unauthorized",
               "offline", "bootloader", "host", "no"}


def parse_adb_devices(text: str) -> list[tuple[str, str]]:
    out = []
    for line in (text or "").splitlines()[1:]:
        parts = line.split()
        # Skip daemon chatter ("* daemon started successfully") and
        # error lines: a real row's state is a known adb state.
        if len(parts) >= 2 and parts[1] in _ADB_STATES:
            out.append((parts[0], parts[1]))
    return out


def parse_fastboot_devices(text: str) -> list[str]:
    out = []
    for line in (text or "").splitlines():
        parts = line.split()
        # Real rows are "<serial>\tfastboot"; error lines like
        # "fastboot: error: ..." must not become a serial.
        if len(parts) >= 2 and parts[1] == "fastboot":
            out.append(parts[0])
    return out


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
    action_kind: str = "command"  # command | first_install_prepare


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
        # First install on a stock, locked device: EasyBLU has to be
        # brought in through SetupLogin first.  One manual action
        # per screen; the xml placement + local APK server step is
        # the only automated part before EasyBLU itself.
        steps.append(WizardStep(
            "factory-reset", "まず初期化してください",
            "充電を50%以上にして、充電ケーブルをつないだまま、"
            "端末を工場出荷状態に初期化してください。\n"
            "初期化すると端末内のデータは全部消えます。\n"
            "初期化が終わってホーム画面が出たら、下のボタンを"
            "押してください。",
            detect="manual"))
        steps.append(WizardStep(
            "connect-mtp", "USBでつないでファイル転送にしてください",
            "USBケーブルで端末をつなぎ、端末側でファイル転送"
            "（MTP）を選んでください。\n"
            "PCから内部ストレージが見える状態にしたら、下の"
            "ボタンを押してください。",
            detect="manual"))
        steps.append(WizardStep(
            "xml-place", "設定ファイルを端末へ置きます",
            "下のボタンを押すと、このPCで配信サーバーを立てて、"
            "設定ファイル（test_environment_info.xml）を内部"
            "ストレージ直下へ自動で置きます。\n"
            "端末とPCは同じWi-Fi（同じLAN）につないでください。"
            "ダウンロードはWi-Fi経由で行われます。",
            detect="manual", action_kind="first_install_prepare",
            action_label="自動で置く"))
        steps.append(WizardStep(
            "setup-taps", "端末側で初期設定を進めてください",
            "ホーム画面の「まず最初に押そう！」→「わかった」と"
            "進めてください。\n"
            "右下に文字が表示されているのを確認してから"
            "「設定を始める」を押してください。\n"
            "表示されていない場合は、前のステップに戻って"
            "設定ファイルを置き直してください。",
            detect="manual"))
        steps.append(WizardStep(
            "wifi", "Wi-Fiにつないでください",
            "PCと同じWi-Fiにつないで「次へ」を押してください。\n"
            "「ダウンロード速度」が出たら、もう一度「次へ」を"
            "押して、端末に触れずに待ってください。",
            detect="manual"))
        steps.append(WizardStep(
            "easyblu-select", "EasyBLUを選んでください",
            "ログイン画面ではなくアプリ一覧が出たら、"
            "「Easy BLU」を選んでOKを押してください。\n"
            "ログイン画面が出た場合は設定ファイルが読めていません。"
            "初期化からやり直してください。",
            detect="manual"))
        steps.append(WizardStep(
            "easyblu", "端末側でEasyBLUを実行してください",
            "EasyBLUを実行して、アンロックできる状態に"
            "してください（CVE-2022-38181利用）。\n"
            "終わったら、開発者向けオプションでUSBデバッグを"
            "ONにして、PCとつないでください。画面に許可が出たら"
            "許可してください。",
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
        "インストールへ進めます。次に「ファイルを確認する」を"
            "押すと、vendor/vbmetaの取り出しから進みます。",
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

# ------------------------------------------------- first install (stock)
# Stock, locked TAB-A05-BA1: no OEM-unlock toggle and no adb, so
# EasyBLU is brought in through SetupLogin.  The xml placed in the
# internal-storage root points the setup download at a URL; instead
# of the author's server, Mefes Tools serves the APK itself from a
# local HTTP server on the LAN.  The APK is fetched from the
# official GitHub Release and SHA-256 verified; it is never bundled
# or redistributed by Mefes (the repo has no license file).
SETUPLOGIN_VERSION = "v1.10.0"
SETUPLOGIN_URL = ("https://github.com/Kobold831/SetupLogin/releases/"
                  "download/v1.10.0/SetupLogin-v1.10.0.apk")
SETUPLOGIN_SHA256 = ("85e7601f58ed434a03375fe311dbfb5c041e8b08d82766"
                     "2b2c59222e65fd9d16")
SETUPLOGIN_SIZE = 26336
SETUPLOGIN_APK_NAME = "TouchSetupLogin.apk"
XML_NAME = "test_environment_info.xml"


def setup_xml(base_url: str) -> bytes:
    """test_environment_info.xml pointing setup downloads at base_url."""
    if not base_url.startswith("http://") or not base_url.endswith("/"):
        raise ValueError("base_url must be http://.../ ")
    return ("<?xml version=\"1.0\" encoding=\"utf-8\"?>\n"
            "<connect_info>\n"
            "  <environment>TouchSetupLogin バイパス有効</environment>\n"
            f"  <version>{SETUPLOGIN_VERSION}</version>\n"
            "  <id>townak</id>\n"
            f"  <url>{base_url}</url>\n"
            "  <text></text>\n"
            "</connect_info>\n").encode("utf-8")


def lan_ip() -> str:
    """This PC's LAN address as the device would reach it."""
    import socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    finally:
        sock.close()


class SetupLoginServer:
    """Serve the verified SetupLogin APK at <base>open/TouchSetupLogin.apk.

    Only that one path (under a random token prefix) is served;
    everything else is 404.  Runs until stop() is called.
    """

    def __init__(self, apk_path: Path, host: str = "", port: int = 0,
                 token: str = ""):
        import secrets
        self.apk_path = Path(apk_path)
        self.token = token or secrets.token_urlsafe(12)
        self.host = host or lan_ip()
        self._port = port
        self._server = None
        self.served = 0

    @property
    def base_url(self) -> str:
        port = self._server.server_address[1] if self._server else self._port
        return f"http://{self.host}:{port}/{self.token}/"

    def start(self) -> str:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        apk_path, token, owner = self.apk_path, self.token, self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != f"/{token}/open/{SETUPLOGIN_APK_NAME}":
                    self.send_error(404)
                    return
                data = apk_path.read_bytes()
                owner.served += 1
                self.send_response(200)
                self.send_header("Content-Type",
                                 "application/vnd.android.package-archive")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("0.0.0.0", self._port), Handler)
        threading.Thread(target=self._server.serve_forever,
                         daemon=True).start()
        return self.base_url

    def stop(self):
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


def fetch_setuplogin(cache_dir: Path, opener=None) -> Path:
    """Download SetupLogin from the official Release, SHA-verified."""
    app = AppEntry(id="setuplogin", name="SetupLogin",
                   package="", version=SETUPLOGIN_VERSION,
                   url=SETUPLOGIN_URL, file=SETUPLOGIN_APK_NAME,
                   sha256=SETUPLOGIN_SHA256, size=SETUPLOGIN_SIZE)
    return download_app(app, Path(cache_dir) / "first-install",
                        opener=opener)


def place_xml_mtp(xml_bytes: bytes, platform: str = "", runner=None,
                  tmp_dir: Path | None = None) -> str:
    """Copy the xml into the device internal-storage root via MTP.

    Returns a short success note.  Raises ValueError with a
    user-facing next action on failure.  runner is injectable.
    """
    import sys
    platform = platform or sys.platform
    run = runner or (lambda cmd: hidden_process.run(
        cmd, capture_output=True, text=True, timeout=120))
    tmp_dir = Path(tmp_dir or ".")
    tmp_dir.mkdir(parents=True, exist_ok=True)
    local = tmp_dir / XML_NAME
    local.write_bytes(xml_bytes)
    if platform.startswith("win"):
        script = (
            "$shell = New-Object -ComObject Shell.Application;"
            "$dev = $shell.NameSpace(17).Items() | Where-Object "
            "{ $_.IsFolder -and $_.Name -match 'TAB|Challenge|Mefes|Android' } "
            "| Select-Object -First 1;"
            "if (-not $dev) { Write-Error 'device-not-found'; exit 2 };"
            "$store = $dev.GetFolder.Items() | Where-Object "
            "{ $_.IsFolder } | Select-Object -First 1;"
            "if (-not $store) { Write-Error 'storage-not-found'; exit 3 };"
            f"$store.GetFolder.CopyHere('{local}', 16);"
            "Start-Sleep -Seconds 2; Write-Output 'ok'")
        r = run(["powershell", "-NoProfile", "-Command", script])
        if r.returncode != 0 or "ok" not in (r.stdout or ""):
            raise ValueError(
                "端末の内部ストレージが見つかりませんでした。"
                "USBをつなぎ直して、端末側でファイル転送（MTP）を"
                "選んでから、もう一度試してください。")
        return "内部ストレージ直下へ置きました（Windows MTP）"
    # Linux: gvfs MTP mount, then a plain copy.
    r = run(["gio", "mount", "-li"])
    mounts = [ln.split("=", 1)[1].strip() for ln in (r.stdout or "").splitlines()
              if ln.strip().startswith("mount_root=") and "mtp" in ln]
    if not mounts:
        r = run(["gio", "list", "mtp://"])
        names = [ln.split()[0] for ln in (r.stdout or "").splitlines() if ln.strip()]
        for name in names:
            run(["gio", "mount", f"mtp://{name}/"])
        r = run(["gio", "mount", "-li"])
        mounts = [ln.split("=", 1)[1].strip()
                  for ln in (r.stdout or "").splitlines()
                  if ln.strip().startswith("mount_root=") and "mtp" in ln]
    if not mounts:
        raise ValueError(
            "端末の内部ストレージが見つかりませんでした。"
            "USBをつなぎ直して、端末側でファイル転送（MTP）を"
            "選んでから、もう一度試してください。")
    dest = Path(mounts[0]) / XML_NAME
    try:
        shutil.copyfile(local, dest)
    except OSError as exc:
        raise ValueError(
            f"設定ファイルを置けませんでした ({exc})。"
            "端末側でファイル転送（MTP）が選ばれているか確認して、"
            "もう一度試してください。") from exc
    return "内部ストレージ直下へ置きました（Linux MTP）"


def prepare_first_install(cache_dir: Path, platform: str = "",
                          runner=None, opener=None, server=None) -> dict:
    """Fetch APK, start the local server, place the xml via MTP.

    Returns {"server": SetupLoginServer, "base_url": str,
    "note": str}.  The caller owns the server and must stop() it
    when the wizard closes.  On failure the server is stopped and
    ValueError carries the next action for the screen.
    """
    apk = fetch_setuplogin(cache_dir, opener=opener)
    server = server or SetupLoginServer(apk)
    base_url = server.start()
    try:
        note = place_xml_mtp(setup_xml(base_url), platform=platform,
                             runner=runner,
                             tmp_dir=Path(cache_dir) / "first-install")
    except Exception:
        server.stop()
        raise
    return {"server": server, "base_url": base_url, "note": note}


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
    started = time.monotonic()
    slept = 0
    while max(time.monotonic() - started, slept) <= timeout:
        sleep(poll)
        slept += poll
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
            guidance="起動を待つ。",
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
    run = runner or (lambda cmd: hidden_process.run(cmd, capture_output=True, timeout=30))
    # base64: recovery exec-out expands LF to CRLF (see
    # extract_device_image), which would shift the ENV offset.
    r = run(_adb_cmd(adb, serial, "exec-out",
                     f"dd if={PARA_DEVICE} bs=1024 count=129 "
                     "2>/dev/null | base64"))
    raw = r.stdout or b""
    if isinstance(raw, str):
        raw = raw.encode()
    try:
        head = base64.b64decode(b"".join(raw.split()), validate=True)
    except (binascii.Error, ValueError):
        return b""
    # A short read must not look like a clean BCB.
    return head if len(head) == 129 * 1024 else b""


def clear_bcb(adb, serial="", emit=lambda m: None, runner=None):
    """Zero ONLY the first 2048 bytes of para; verify ENV at 0x20000.

    Never uses conv= (recovery toybox dd rejects it) and never erases para.
    Returns True only after readback proves head=zero and ENV intact.
    """
    import tempfile
    run = runner or (lambda cmd: hidden_process.run(cmd, capture_output=True,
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
    run = runner or (lambda cmd: hidden_process.run(cmd, capture_output=True,
                                                text=True, timeout=15))
    started = _time.monotonic()
    slept = 0
    waited = 0
    recovery_since = None
    cleared = False
    while waited <= timeout:
        waited = max(_time.monotonic() - started, slept)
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
        if int(waited) % 60 == 0 and waited:
            emit(f"  起動待ち中… {int(waited)}秒 (初回起動は数分かかります)")
        sleep(poll)
        slept += poll
    emit("  起動待ちがタイムアウトしました。画面を確認してください")
    return False


# ------------------------------------------------------------------ journal
JOURNAL_NAME = "mefes-install-journal.json"
LOG_NAME = "mefes-install.log"


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def journal_path(base_dir: Path | None = None,
                 state_dir: Path | None = None) -> Path:
    """Journal in the per-user state dir, not the install folder.

    base_dir is accepted for old callers/tests that pass an explicit
    folder; the GUI passes state_dir (or nothing) so a read-only
    install folder cannot kill a run halfway.
    """
    if state_dir is not None:
        return Path(state_dir) / JOURNAL_NAME
    if base_dir is not None:
        return Path(base_dir) / JOURNAL_NAME
    return default_state_dir() / JOURNAL_NAME


def log_path(base_dir: Path | None = None,
             state_dir: Path | None = None) -> Path:
    if state_dir is not None:
        return Path(state_dir) / LOG_NAME
    if base_dir is not None:
        return Path(base_dir) / LOG_NAME
    return default_state_dir() / LOG_NAME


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
        "root_magisk": options.root_magisk,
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
                          encoding="utf-8-sig")
    return data


def _save_journal(path: Path, data: dict) -> None:
    data["updated_at"] = _now_iso()
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2),
                          encoding="utf-8-sig")


def load_journal(path: Path) -> dict | None:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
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


def incomplete_journal(base_dir: Path | None = None,
                       state_dir: Path | None = None) -> dict | None:
    """Journal of an interrupted/failed real run, else None.

    Checks the per-user state dir first, then the legacy install
    folder, so a journal written by an older build is still found
    after the move.
    """
    if state_dir is not None:
        candidates = [journal_path(state_dir=state_dir)]
        if base_dir is not None:
            candidates.append(journal_path(base_dir))
    elif base_dir is not None:
        candidates = [journal_path(base_dir), journal_path()]
    else:
        candidates = [journal_path()]
    for path in candidates:
        data = load_journal(path)
        if data and data.get("status") in (
                "running", "failed", "cancelled"):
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
        "書き込み済みの部分は同じ内容で上書きされるだけです。"
    )


# ------------------------------------------------------------------ execute
@dataclass
class ExecEvent:
    kind: str        # step | output | done | error | cancelled
    message: str
    step_index: int = -1


def _step_timeouts(step: Step, ctx: dict) -> tuple[float, float]:
    """(total, no-output stall) seconds for a command step."""
    argv = step.argv or []
    joined = " ".join(argv)
    if " flash " in f" {joined} ":
        total, stall = 900.0, 180.0
    elif step.kind == "reboot":
        total, stall = 60.0, 60.0
    elif " install " in f" {joined} ":
        total, stall = 300.0, 120.0
    elif any(w in argv for w in ("erase", "format:ext4")):
        total, stall = 300.0, 120.0
    else:
        total, stall = 300.0, 120.0
    total = float(step.params.get("timeout", ctx.get("step_timeout", total)))
    stall = float(step.params.get(
        "stall_timeout", ctx.get("stall_timeout", stall)))
    return total, stall


def _terminate(proc) -> None:
    for action in ("terminate", "kill"):
        fn = getattr(proc, action, None)
        if fn is None:
            continue
        try:
            fn()
        except Exception:
            continue
        try:
            proc.wait(timeout=5)
            return
        except Exception:
            continue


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
    partial_details: list[dict] = []
    failed_apps: set[str] = set()
    gate_passed = False
    journal = ctx.get("journal_path") if not dry_run else None
    log_file = ctx.get("log_path") if not dry_run else None

    def emit(kind, message, idx=-1):
        if log_file:
            try:
                with Path(log_file).open("a", encoding="utf-8-sig") as fh:
                    fh.write(f"{_now_iso()} {message}\n")
            except OSError:
                pass
        if on_event:
            on_event(ExecEvent(kind, message, idx))

    def fail(i, step, message):
        if step.optional:
            partial.append(step.title)
            partial_details.append({
                "title": step.title, "kind": step.kind,
                "app_id": step.params.get("app_id", "")})
            ctx["partial_details"] = partial_details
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
                try:
                    if runner is not None:
                        ok = bool(runner(emit=lambda m: emit("output", m, i)))
                    else:
                        ok = run_root_patch(
                            ctx["manifest"],
                            adb=ctx.get("adb", "adb"),
                            fastboot=ctx.get("fastboot", "fastboot"),
                            serial=ctx.get("serial", ""),
                            apk_dir=Path(ctx.get("apk_dir") or
                                         Path(ctx.get("base_dir", ".")) / "apps"),
                            cache_dir=Path(ctx.get("rom_cache_dir") or
                                           default_rom_cache_dir(ctx["manifest"])),
                            emit=lambda m: emit("output", m, i),
                            should_cancel=should_cancel,
                            runner=ctx.get("runner"), popen=ctx.get("popen"),
                            sleep=ctx.get("sleep"))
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
        popen = ctx.get("popen") or hidden_process.popen
        try:
            proc = popen(step.argv, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, bufsize=1)
        except OSError as exc:
            if not fail(i, step, f"コマンドを実行できません: {exc}"):
                ctx["partial_failures"] = partial
                return False
            continue
        # Stall detection: a hung fastboot flash must not wait
        # forever with cancel dead.  Per-step total timeout plus
        # a no-output stall timeout; output resets the stall clock.
        timeout, stall = _step_timeouts(step, ctx)
        output_lines = []
        lines_q: queue.Queue = queue.Queue()

        def _reader():
            try:
                if proc.stdout is not None:
                    for line in proc.stdout:
                        lines_q.put(line)
            except Exception:
                pass
            lines_q.put(None)

        threading.Thread(target=_reader, daemon=True).start()
        started = last_output = last_notice = time.monotonic()
        stalled = timed_out = cancelled_mid = False
        while True:
            try:
                line = lines_q.get(timeout=0.2)
            except queue.Empty:
                line = ""
            now = time.monotonic()
            if line is None:
                break
            if line:
                output_lines.append(line)
                emit("output", "  " + line.rstrip(), i)
                last_output = now
                continue
            if should_cancel and should_cancel() \
                    and not step.destructive:
                cancelled_mid = True
                break
            if now - started >= timeout:
                timed_out = True
                break
            if now - last_output >= stall:
                stalled = True
                break
            if now - last_notice >= 30 and now - last_output >= 30:
                last_notice = now
                emit("output",
                     f"  実行中です（出力なし {int(now - last_output)}秒）。"
                     "ケーブルには触らないでください。", i)
        if stalled or timed_out or cancelled_mid:
            _terminate(proc)
        rc = proc.wait()
        if cancelled_mid:
            emit("cancelled",
                 f"ステップ{i + 1}「{step.title}」を中止しました", i)
            if journal:
                journal_record(journal, i, step.title, "cancelled")
            ctx["partial_failures"] = partial
            return False
        if stalled or timed_out:
            limit = stall if stalled else timeout
            msg = (f"ステップ{i + 1}「{step.title}」が"
                   f"{int(limit)}秒間進まなかったため止めました。"
                   "端末の画面とUSBケーブルを確認してください。"
                   "fastboot画面のままなら、ケーブルを抜かずに"
                   "もう一度実行してください（書き込み済みの部分は"
                   "同じ内容で上書きされます）。"
                   "画面が固まっている場合は電源長押しで"
                   "再起動してからやり直してください。")
            if not fail(i, step, msg):
                ctx["partial_failures"] = partial
                return False
            continue
        # adb install / fastboot can report failure in text with rc=0.
        joined = "".join(output_lines)
        if rc == 0 and ("FAILED" in joined or "Failure [" in joined):
            rc = 1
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
    ctx["partial_details"] = partial_details
    if partial:
        kinds = {d["kind"] for d in partial_details}
        if kinds == {"root_patch"}:
            tail = "root化だけ失敗しました。OSは使えます。"
        elif kinds <= {"app_fetch", "app_prefetch", "cmd"}:
            tail = "「アプリだけ再試行」で後から入れ直せます。"
        else:
            tail = "失敗した項目だけ後からやり直せます。"
        emit("partial",
             "OSのインストールは完了しましたが、一部が失敗しました: "
             + ", ".join(partial) + "。" + tail)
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
    data = json.loads(Path(manifest_path).read_text(encoding="utf-8-sig"))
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
    tmp = dest.with_suffix(dest.suffix + f".{os.getpid()}.part")
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                app.url, headers={"User-Agent": "Mefes/0.2"})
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
            if retries > 0:
                return download_app(app, cache_dir, progress=progress,
                                    timeout=timeout, retries=retries - 1,
                                    opener=opener, sleep=sleep)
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


# ---------------------------------------------------------------- root impl
MAGISK_PATCH_FILES = {
    "assets/boot_patch.sh": "boot_patch.sh",
    "assets/util_functions.sh": "util_functions.sh",
    "assets/stub.apk": "stub.apk",
    "lib/arm64-v8a/libmagiskboot.so": "magiskboot",
    "lib/arm64-v8a/libmagiskinit.so": "magiskinit",
    "lib/arm64-v8a/libmagisk64.so": "magisk64",
    "lib/armeabi-v7a/libmagisk32.so": "magisk32",
    "lib/arm64-v8a/libbusybox.so": "busybox",
}
# Flags proven on this device (2026-12-31, Magisk v27.0): legacy SAR
# (no ramdisk), verity/encryption untouched, no vbmeta flag. The patch
# runs on booted Android via adb shell, exactly like the Magisk app, so
# BOOTMODE=true: boot_patch.sh then queries --preinit-device and writes
# PREINITDEVICE into the ramdisk config. With BOOTMODE=false (recovery)
# that entry is missing and the app keeps demanding a reflash
# ("recovery mode cannot get correct device info"); abort would also run
# recovery_cleanup and unmount /system under the live OS.
ROOT_PATCH_ENV = ("BOOTMODE=true KEEPVERITY=true KEEPFORCEENCRYPT=true "
                  "PATCHVBMETAFLAG=false RECOVERYMODE=false LEGACYSAR=true")
ROOT_REMOTE_DIR = "/data/local/tmp/mefes-root"


def magisk_app_entry(manifest: Manifest) -> AppEntry:
    cfg = manifest.root or {}
    return AppEntry(
        id="magisk", name="Magisk", package="com.topjohnwu.magisk",
        version=str(cfg.get("version", "")), url=str(cfg.get("url", "")),
        file=f"Magisk-v{cfg.get('version', '?')}.apk",
        sha256=str(cfg.get("sha256", "")), size=int(cfg.get("size", 0) or 0))


def extract_magisk_patch_files(apk: Path, dest_dir: Path) -> list[Path]:
    """Unpack only the boot-patch payload from the verified Magisk APK."""
    import zipfile
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    out = []
    with zipfile.ZipFile(apk) as zf:
        names = set(zf.namelist())
        missing = [n for n in MAGISK_PATCH_FILES if n not in names]
        if missing:
            raise ValueError(f"Magisk APKに必要なファイルがありません: {missing}")
        for src, name in MAGISK_PATCH_FILES.items():
            dest = dest_dir / name
            dest.write_bytes(zf.read(src))
            out.append(dest)
    return out


def _root_run(runner, cmd, timeout=120):
    if runner is None:
        return hidden_process.run(cmd, capture_output=True, text=True,
                                  timeout=timeout)
    import inspect
    try:
        params = inspect.signature(runner).parameters
        accepts = ("timeout" in params or any(
            pr.kind == inspect.Parameter.VAR_KEYWORD
            for pr in params.values()))
    except (TypeError, ValueError):
        accepts = False
    return runner(cmd, timeout=timeout) if accepts else runner(cmd)


def _wait_adb_state(adb, serial, want, timeout=180, runner=None, sleep=None,
                    should_cancel=None):
    sleep = sleep or time.sleep
    started = time.monotonic()
    slept = 0
    while max(time.monotonic() - started, slept) <= timeout:
        if should_cancel and should_cancel():
            return False
        try:
            r = _root_run(runner, [adb, "devices"], timeout=15)
            devices = dict(parse_adb_devices(r.stdout or ""))
        except Exception:
            devices = {}
        state = devices.get(serial) if serial else (
            next(iter(devices.values())) if len(devices) == 1 else None)
        if state in want:
            return True
        sleep(3)
        slept += 3
    return False


def run_root_patch(manifest: Manifest, adb="adb", fastboot="fastboot",
                   serial="", apk_dir=Path("apps"), cache_dir=Path("."),
                   emit=lambda m: None, should_cancel=None,
                   runner=None, popen=None, sleep=None) -> bool:
    """Optional Magisk root: stock boot out via recovery, patch on-device,
    flash boot ONLY, keep stock boot for unroot. Default OFF in the GUI;
    this runs only on explicit opt-in. Failure is partial success for
    the OS install (the step is optional), and a failed boot after the
    flash triggers a best-effort stock-boot restore.
    """
    ready, why = root_ready(manifest)
    if not ready:
        emit(f"  {why}")
        return False
    cfg = manifest.root or {}
    boot_size = int(cfg.get("boot_size", 0) or 0)
    stock_sha = str(cfg.get("stock_boot_sha256", "")).lower()
    root_cache = Path(cache_dir) / "root"
    root_cache.mkdir(parents=True, exist_ok=True)
    stock_boot = root_cache / "stock_boot.img"
    patched_boot = root_cache / "magisk_patched_boot.img"

    def cancelled():
        return bool(should_cancel and should_cancel())

    # 1. Magisk APK, pinned + SHA verified (bundled copy reused).
    app = magisk_app_entry(manifest)
    apk = fetch_app(app, Path(apk_dir), emit=emit)
    if cancelled():
        return False

    # 2. Stock boot from the user's own device via recovery (read-only).
    #    Reuse a cached stock boot only on exact pinned-hash match.
    if not (stock_sha and _file_matches(stock_boot, stock_sha, boot_size)):
        emit("  純正bootを取り出すためリカバリへ再起動します")
        _root_run(runner, _adb_cmd(adb, serial, "reboot", "recovery"),
                  timeout=30)
        if not _wait_adb_state(adb, serial, ("recovery",), runner=runner,
                               sleep=sleep, should_cancel=should_cancel):
            emit("  リカバリに入れませんでした。root化を中止します")
            return False
        img = ImageEntry(partition="boot", file="boot.img",
                         sha256=stock_sha or "0" * 64, size=boot_size,
                         source="device")
        try:
            got = extract_device_image(adb, img, root_cache,
                                       serial=serial, popen=popen)
        except Exception as exc:
            emit(f"  純正bootを取り出せませんでした: {exc}")
            _root_run(runner, _adb_cmd(adb, serial, "reboot"), timeout=30)
            wait_for_boot(adb, serial, emit=emit, should_cancel=should_cancel,
                          runner=runner, sleep=sleep)
            return False
        got.replace(stock_boot)
        emit("  通常起動へ戻ります")
        _root_run(runner, _adb_cmd(adb, serial, "reboot"), timeout=30)
        if not wait_for_boot(adb, serial, emit=emit,
                             should_cancel=should_cancel,
                             runner=runner, sleep=sleep):
            emit("  起動完了を確認できませんでした。root化を中止します")
            return False
    digest = sha256_file(stock_boot)
    if boot_size and stock_boot.stat().st_size != boot_size:
        emit("  bootのサイズが想定と違います。root化を中止します")
        return False
    if stock_sha and digest != stock_sha:
        emit(f"  bootが想定の純正bootと違います (SHA-256 {digest[:12]}…)。"
             "既にroot化済みか、別のbootのため中止します")
        return False
    emit(f"  純正bootを確認しました (解除用に保持: {stock_boot})")
    if cancelled():
        return False

    # 3. Magisk app + on-device patch with the proven flag set.
    r = _root_run(runner, _adb_cmd(adb, serial, "install", "-r", str(apk)),
                  timeout=180)
    if getattr(r, "returncode", 1) != 0:
        emit(f"  Magiskアプリを入れられませんでした: "
             f"{(r.stdout or '') + (r.stderr or '')}".strip())
        return False
    patch_dir = root_cache / "patch"
    extract_magisk_patch_files(apk, patch_dir)
    _root_run(runner, _adb_cmd(adb, serial, "shell", "rm", "-rf",
                               ROOT_REMOTE_DIR), timeout=30)
    _root_run(runner, _adb_cmd(adb, serial, "shell", "mkdir", "-p",
                               ROOT_REMOTE_DIR), timeout=30)
    for f in sorted(patch_dir.iterdir()):
        r = _root_run(runner, _adb_cmd(
            adb, serial, "push", str(f), f"{ROOT_REMOTE_DIR}/{f.name}"),
            timeout=120)
        if getattr(r, "returncode", 1) != 0:
            emit(f"  {f.name} を端末へ送れませんでした")
            return False
    r = _root_run(runner, _adb_cmd(
        adb, serial, "push", str(stock_boot), f"{ROOT_REMOTE_DIR}/boot.img"),
        timeout=120)
    if getattr(r, "returncode", 1) != 0:
        emit("  純正bootを端末へ送れませんでした")
        return False
    emit("  端末上でbootをパッチします")
    cmd = (f"cd {ROOT_REMOTE_DIR} && chmod 755 magiskboot magiskinit "
           f"magisk64 magisk32 busybox && {ROOT_PATCH_ENV} "
           f"sh boot_patch.sh boot.img")
    r = _root_run(runner, _adb_cmd(adb, serial, "shell", cmd), timeout=300)
    out = (r.stdout or "") + (r.stderr or "")
    for line in out.splitlines():
        if line.strip():
            emit(f"  {line.rstrip()}")
    if getattr(r, "returncode", 1) != 0 or "Repack to boot image" not in out:
        emit("  bootのパッチに失敗しました。書き込みはしていません")
        return False
    r = _root_run(runner, _adb_cmd(
        adb, serial, "pull", f"{ROOT_REMOTE_DIR}/new-boot.img",
        str(patched_boot)), timeout=120)
    if getattr(r, "returncode", 1) != 0 or not patched_boot.is_file():
        emit("  パッチ済みbootを取り出せませんでした")
        return False
    head = patched_boot.read_bytes()[:8]
    if head != b"ANDROID!" or (boot_size and
                               patched_boot.stat().st_size > boot_size):
        emit("  パッチ済みbootが不正です。書き込みはしていません")
        return False
    emit(f"  パッチ済みbootを確認しました "
         f"(SHA-256 {sha256_file(patched_boot)[:12]}…)")
    if cancelled():
        return False

    # 4. Flash boot ONLY, after the same product/unlocked gate.
    def flash_boot(image: Path) -> bool:
        info = enter_fastboot(adb, fastboot, expected_serial=serial,
                              emit=emit, runner=runner, sleep=sleep)
        if info is None:
            return False
        fb = [fastboot, "-s", info.serial]
        r = _root_run(runner, fb + ["flash", "boot", str(image.resolve())],
                      timeout=300)
        out = (r.stdout or "") + (r.stderr or "")
        for line in out.splitlines():
            if line.strip():
                emit(f"  {line.rstrip()}")
        if getattr(r, "returncode", 1) != 0:
            return False
        # fastboot reboot may die with a protocol error as the device
        # leaves fastboot; boot completion is the judge.
        _root_run(runner, fb + ["reboot"], timeout=60)
        return True

    emit("  bootだけ書き込みます (他は触りません)")
    if not flash_boot(patched_boot):
        emit("  bootの書き込みに失敗しました")
        return False
    if not wait_for_boot(adb, serial, emit=emit, should_cancel=should_cancel,
                         runner=runner, sleep=sleep):
        emit("  root化後に起動しません。純正bootへ戻します")
        if flash_boot(stock_boot) and wait_for_boot(
                adb, serial, emit=emit, runner=runner, sleep=sleep):
            emit("  純正bootへ戻して起動を確認しました (rootなし)")
        else:
            emit("  純正bootへ戻せませんでした。ケーブルを抜かず、"
                 "ブートローダーで止めて再試行してください")
        return False

    # 5. Verify: Magisk daemon answers; su may need an on-screen grant.
    r = _root_run(runner, _adb_cmd(adb, serial, "shell", "magisk", "-v"),
                  timeout=30)
    ver = ((r.stdout or "") + (r.stderr or "")).strip()
    if ver:
        emit(f"  Magisk {ver} が動いています")
    try:
        r = _root_run(runner, _adb_cmd(adb, serial, "shell", "su", "-c", "id"),
                      timeout=30)
        out = ((r.stdout or "") + (r.stderr or "")).strip()
    except Exception:
        out = ""
    if "uid=0" in out:
        emit("  root確認: uid=0")
    else:
        emit("  rootの許可は端末画面で出ます。Magiskを開いて許可してください")
    emit(f"  root化完了。解除は純正boot ({stock_boot}) の再書き込みです")
    return True
