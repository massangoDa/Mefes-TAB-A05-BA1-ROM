"""OS detection and adb/fastboot resolution for Windows and Linux.

Resolution order (no bundled Google binaries, see artifacts.py):
1. Fetched cache: <cache>/platform-tools-<os>-37.0.1/platform-tools/
2. A platform-tools/ folder next to the installer (user-supplied)
3. PATH
If none exists, ensure_platform_tools() fetches the pinned official
archive into the per-user cache.  No admin/root needed for tools.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from . import artifacts


def detect_os(platform_name: str | None = None) -> str:
    name = sys.platform if platform_name is None else platform_name
    if name.startswith("win"):
        return "windows"
    if name.startswith("linux"):
        return "linux"
    return "unsupported"


def tool_filename(name: str, os_name: str) -> str:
    return f"{name}.exe" if os_name == "windows" else name


def installer_base_dir(argv0: str | None = None,
                       frozen: bool | None = None) -> Path:
    """Directory that holds manifest.json/images next to the installer.

    PyInstaller onefile extracts to a temp dir, so __file__ is wrong
    there; sys.executable's directory is the package folder.  The
    packaging therefore uses onedir (see packaging/), and this helper
    works for both frozen and source runs.
    """
    is_frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    if is_frozen:
        return Path(sys.executable).resolve().parent
    if argv0:
        return Path(argv0).resolve().parent
    return Path(__file__).resolve().parent.parent


def candidate_tool_dirs(os_name: str, base_dir: Path, cache_dir: Path):
    version = artifacts.PLATFORM_TOOLS_VERSION
    yield cache_dir / f"platform-tools-{os_name}-{version}" / "platform-tools"
    yield base_dir / "platform-tools"
    yield base_dir


def find_tools(os_name: str, base_dir: Path, cache_dir: Path,
               which=shutil.which) -> dict[str, Path | None]:
    found: dict[str, Path | None] = {}
    for name in ("adb", "fastboot"):
        filename = tool_filename(name, os_name)
        hit = None
        for directory in candidate_tool_dirs(os_name, base_dir, cache_dir):
            cand = directory / filename
            if cand.is_file():
                hit = cand
                break
        if hit is None:
            on_path = which(filename) or which(name)
            hit = Path(on_path) if on_path else None
        found[name] = hit
    return found


def ensure_platform_tools(os_name: str, base_dir: Path,
                          cache_dir: Path | None = None, opener=None,
                          progress=None) -> dict[str, Path]:
    """Return {'adb': Path, 'fastboot': Path}, fetching if needed."""
    if os_name not in ("windows", "linux"):
        raise ValueError(f"unsupported OS: {os_name}")
    cache = cache_dir or artifacts.cache_dir_for(os_name)
    tools = find_tools(os_name, base_dir, cache)
    if tools["adb"] and tools["fastboot"]:
        return {k: v for k, v in tools.items() if v is not None}
    artifact = artifacts.platform_tools_artifact(os_name)
    extracted = artifacts.ensure_artifact(
        artifact, cache, opener=opener, progress=progress)
    tool_dir = extracted / "platform-tools"
    result = {}
    for name in ("adb", "fastboot"):
        path = tool_dir / tool_filename(name, os_name)
        if not path.is_file():
            raise FileNotFoundError(f"{path} missing after fetch")
        if os_name == "linux":
            path.chmod(path.stat().st_mode | 0o111)
        result[name] = path
    return result


def arch_supported(os_name: str, machine: str | None = None) -> bool:
    """Google platform-tools and the MTK VCOM driver are x86_64 only
    (plus x86 for the driver).  Windows on ARM / Linux ARM64 cannot
    run them; say so instead of failing mysteriously."""
    import platform
    m = (machine or platform.machine()).lower()
    return m in ("amd64", "x86_64", "x64", "i386", "i686", "x86")
