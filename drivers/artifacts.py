"""Pinned official downloads for platform-tools and USB drivers.

License stance (safe side): the Android SDK License (3.4 in current
wording, 3.3 in older) prohibits redistributing the SDK or distributing
software incorporating part of it, except where an open-source license
for a component says otherwise.  Google's prebuilt platform-tools and
USB driver binaries are therefore NOT bundled with Mefes Installer.
Instead the installer fetches them on first run from the official
source, with a pinned version and SHA-256 verification, and caches
them per-user.  The same applies to MediaTek's VCOM driver, fetched
from the Microsoft Update Catalog.

Hashes below were measured 2026-12-31 from the official URLs.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import time

import hidden_process
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Artifact:
    name: str
    version: str
    url: str
    sha256: str
    size: int
    kind: str  # zip | cab
    # Directory (relative to extract root) that must exist afterwards.
    expect_dir: str


PLATFORM_TOOLS_VERSION = "37.0.1"

ARTIFACTS: dict[str, Artifact] = {
    "platform-tools-windows": Artifact(
        name="platform-tools-windows",
        version=PLATFORM_TOOLS_VERSION,
        url="https://dl.google.com/android/repository/"
            "platform-tools_r37.0.1-win.zip",
        sha256="45f4d63113e895ebde0c90f194099a4676b6ac653bd28d54314a9e022bbc1a99",
        size=8044989,
        kind="zip",
        expect_dir="platform-tools",
    ),
    "platform-tools-linux": Artifact(
        name="platform-tools-linux",
        version=PLATFORM_TOOLS_VERSION,
        url="https://dl.google.com/android/repository/"
            "platform-tools_r37.0.1-linux.zip",
        sha256="d230f13842f60f782a8645f9c813f8f845bf36089ea7289f28c48f17979313f1",
        size=9054187,
        kind="zip",
        expect_dir="platform-tools",
    ),
    # Google USB Driver r13.  NOTE: android_winusb.inf only lists
    # VID_18D1 (Google) IDs; it does not match MediaTek 0E8D:201C by
    # itself.  See windows_drivers.py for how it is used.
    "google-usb-driver": Artifact(
        name="google-usb-driver",
        version="r13",
        url="https://dl.google.com/android/repository/"
            "usb_driver_r13-windows.zip",
        sha256="360b01d3dfb6c41621a3a64ae570dfac2c9a40cca1b5a1f136ae90d02f5e9e0b",
        size=8682039,
        kind="zip",
        expect_dir="usb_driver",
    ),
    # MediaTek PreLoader/BROM/DA USB VCOM driver 3.0.1504.0, signed by
    # Microsoft Windows Hardware Compatibility Publisher, served from
    # the Microsoft Update Catalog.  Covers VID_0E8D PID 0003/2000/2001
    # (serial VCOM).  It does NOT provide the fastboot WinUSB binding.
    "mtk-vcom-driver": Artifact(
        name="mtk-vcom-driver",
        version="3.0.1504.0",
        url="https://catalog.s.download.windowsupdate.com/d/msdownload/"
            "update/driver/drvs/2016/07/"
            "20896845_fdc6bb5aa9a9bac99adf85d931d6c21d1130a96e.cab",
        sha256="ce72e97c07582ad41debfaeee6f6284ecd28285df5f9caa05193653fb236561f",
        size=129336,
        kind="cab",
        expect_dir=".",
    ),
}


def platform_tools_artifact(os_name: str) -> Artifact:
    if os_name == "windows":
        return ARTIFACTS["platform-tools-windows"]
    if os_name == "linux":
        return ARTIFACTS["platform-tools-linux"]
    raise ValueError(f"unsupported OS: {os_name}")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_artifact_file(artifact: Artifact, path: Path) -> bool:
    return (path.is_file()
            and path.stat().st_size == artifact.size
            and sha256_file(path) == artifact.sha256)


def download(artifact: Artifact, dest: Path, opener=None,
             progress=None, retries: int = 3, sleep=None) -> Path:
    """Download to dest.part, verify size+SHA-256, then rename.

    Network errors and clean-cut truncations (size/SHA mismatch) both
    retry with backoff; a bad download is never extracted or executed.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + f".{os.getpid()}.part")
    open_url = opener or (lambda url: urllib.request.urlopen(url, timeout=60))
    sleep = sleep or time.sleep
    last = None
    for attempt in range(retries):
        try:
            done = 0
            with open_url(artifact.url) as resp, open(part, "wb") as out:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done, artifact.size)
            if verify_artifact_file(artifact, part):
                part.replace(dest)
                return dest
            last = ValueError(
                f"{artifact.name} {artifact.version}: size/SHA-256 "
                "mismatch, download discarded")
        except Exception as exc:  # network error / timeout: retry
            last = exc
        part.unlink(missing_ok=True)
        if attempt + 1 < retries:
            sleep(2 * (attempt + 1))
    raise last


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> Path:
    """Extract a zip, rejecting absolute paths and .. traversal."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    root = dest_dir.resolve()
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            target = (root / info.filename).resolve()
            if root != target and root not in target.parents:
                raise ValueError(f"unsafe zip entry: {info.filename}")
        z.extractall(root)
    return dest_dir


def extract_cab(cab_path: Path, dest_dir: Path, runner=None) -> Path:
    """Extract a .cab with Windows' built-in expand.exe.

    Only available on Windows; on other OSes this raises so tests and
    dry-runs never silently pretend it worked.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    run = runner or hidden_process.run
    expand = shutil.which("expand") or r"C:\Windows\System32\expand.exe"
    result = run([expand, "-F:*", str(cab_path), str(dest_dir)],
                 capture_output=True, text=True, encoding="cp932", errors="replace", timeout=120)
    if result.returncode != 0:
        raise RuntimeError(f"expand failed: {(result.stdout or '').strip()} {(result.stderr or '').strip()}")
    return dest_dir


def _extract_content_ok(artifact: Artifact, root: Path) -> bool:
    """Extracted tree still holds the files we actually use.

    A marker alone is not proof: AV quarantine or a user deleting
    adb.exe must trigger re-extraction, not a permanent failure.
    """
    if artifact.expect_dir == ".":
        return any(root.iterdir()) if root.is_dir() else False
    base = root / artifact.expect_dir
    if not base.is_dir():
        return False
    if artifact.name.startswith("platform-tools"):
        exe = ".exe" if artifact.name.endswith("windows") else ""
        return (base / f"adb{exe}").is_file() and \
            (base / f"fastboot{exe}").is_file()
    return any(base.iterdir())


def ensure_artifact(artifact: Artifact, cache_dir: Path, opener=None,
                    runner=None, progress=None) -> Path:
    """Return the extracted directory for artifact, fetching if needed.

    Layout: cache_dir/<name>-<version>/ (extracted) and the verified
    archive next to it as <name>-<version>.<kind>.  A cached archive is
    re-verified before reuse; a corrupt cache is refetched.
    """
    cache_dir = Path(cache_dir)
    extract_dir = cache_dir / f"{artifact.name}-{artifact.version}"
    archive = cache_dir / f"{artifact.name}-{artifact.version}.{artifact.kind}"
    marker = extract_dir / ".mefes-verified"
    try:
        marker_ok = (marker.is_file()
                     and marker.read_text(encoding="utf-8").strip()
                     == artifact.sha256)
    except (OSError, UnicodeDecodeError):
        marker_ok = False
    if marker_ok and _extract_content_ok(artifact, extract_dir):
        return extract_dir
    if not verify_artifact_file(artifact, archive):
        archive.unlink(missing_ok=True)
        download(artifact, archive, opener=opener, progress=progress)
    tmp_dir = cache_dir / f".{artifact.name}-{artifact.version}.{os.getpid()}.tmp"
    shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True)
    try:
        if artifact.kind == "zip":
            safe_extract_zip(archive, tmp_dir)
        elif artifact.kind == "cab":
            extract_cab(archive, tmp_dir, runner=runner)
        else:
            raise ValueError(f"unknown artifact kind: {artifact.kind}")
        if not _extract_content_ok(artifact, tmp_dir):
            raise ValueError(
                f"{artifact.name}: expected {artifact.expect_dir} "
                "after extraction")
        shutil.rmtree(extract_dir, ignore_errors=True)
        tmp_dir.replace(extract_dir)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    marker.write_text(artifact.sha256 + "\n", encoding="utf-8")
    return extract_dir


def cache_dir_for(os_name: str, environ=None, home=None) -> Path:
    """Per-user cache; never requires admin/root for tools."""
    environ = os.environ if environ is None else environ
    home = Path.home() if home is None else Path(home)
    if os_name == "windows":
        base = environ.get("LOCALAPPDATA") or str(home / "AppData" / "Local")
        return Path(base) / "Mefes" / "cache"
    xdg = environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg and Path(xdg).is_absolute() else home / ".cache"
    return base / "mefes"
