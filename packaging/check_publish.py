#!/usr/bin/env python3
"""Pre-publish check: required files, no secrets, no ROM/APK anywhere.

Run from mefes/installer/. Exits nonzero on any problem. This is a
mechanical guard, not a license review.

Besides the source tree, assembled artifacts are inspected too:
- every .zip under the installer tree (dist/build included) must not
  contain ROM images, APKs, or adb/fastboot binaries;
- assembled package folders under dist/build must not contain ROM
  images unless the folder is clearly marked LOCAL (name contains
  "LOCAL" and a LOCAL-ONLY-DO-NOT-DISTRIBUTE.txt warning is present);
- the sibling avb41-gui local package (device images + install log
  with a real serial) must carry its do-not-distribute warning.
"""
from __future__ import annotations
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REQUIRED = ["README.md", "LICENSE", "NOTICE.md", "manifest.json",
            "mefes_installer.py", "installer_core.py", ".gitignore"]
SKIP_DIRS = {"dist", "build", "backup-wizard", "__pycache__",
             ".venv-build", ".pytest_cache", "images", "apps", "cache",
             ".winbuild"}
SECRET_RE = re.compile(
    r"(ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|AKIA[0-9A-Z]{16})")
FORBIDDEN_SUFFIX = {".img", ".apk", ".part"}
FORBIDDEN_ZIP_NAMES = {"vendor.img", "vbmeta.img", "boot.img",
                       "vendor-patch.json",
                       "adb", "adb.exe", "fastboot", "fastboot.exe",
                       "platform-tools", "usb_driver",
                       "android_winusb.inf", "cdc-acm.inf"}
LOCAL_WARNING = "LOCAL-ONLY-DO-NOT-DISTRIBUTE.txt"


def check_zips(problems):
    for path in ROOT.rglob("*.zip"):
        rel = path.relative_to(ROOT)
        if any(part in {".venv-build", ".winbuild", "__pycache__"}
               or part.startswith("backup-") for part in rel.parts):
            continue
        try:
            with zipfile.ZipFile(path) as zf:
                names = zf.namelist()
        except zipfile.BadZipFile:
            problems.append(f"unreadable zip: {rel}")
            continue
        for name in names:
            base = Path(name).name
            if (base in FORBIDDEN_ZIP_NAMES
                    or Path(name).suffix in FORBIDDEN_SUFFIX):
                problems.append(f"forbidden entry in zip {rel}: {name}")


def check_assembled(problems):
    for top in ("dist", "build"):
        base = ROOT / top
        if not base.is_dir():
            continue
        for img in base.rglob("*.img"):
            rel = img.relative_to(ROOT)
            pkg = None
            for parent in img.parents:
                if parent == base:
                    break
                pkg = parent
            marked = (pkg is not None and "LOCAL" in pkg.name
                      and (pkg / LOCAL_WARNING).is_file())
            if not marked:
                problems.append(
                    f"ROM image in assembled artifact not marked "
                    f"LOCAL: {rel} (rename the package folder to "
                    f"*LOCAL* and add {LOCAL_WARNING}, or remove "
                    f"the image before publishing)")


def check_local_packages(problems):
    gui = ROOT.parent / "avb41-gui"
    if gui.is_dir() and not (gui / LOCAL_WARNING).is_file():
        problems.append(
            f"local package {gui} lacks {LOCAL_WARNING} "
            f"(contains device images and install logs)")


def main() -> int:
    problems = []
    for name in REQUIRED:
        if not (ROOT / name).is_file():
            problems.append(f"missing required file: {name}")
    for path in ROOT.rglob("*"):
        rel = path.relative_to(ROOT)
        if any(part in SKIP_DIRS or part.startswith("backup-")
               for part in rel.parts):
            continue
        if path.is_file() and path.suffix in FORBIDDEN_SUFFIX:
            problems.append(f"forbidden file in repo tree: {rel}")
        if path.is_file() and path.name == "vendor-patch.json":
            # Vendor is generated locally by transformation rules
            # in installer_core.py; distributed byte fragments of
            # the proprietary vendor must never come back.
            problems.append(f"forbidden file in repo tree: {rel}")
        if path.is_file() and path.suffix in {".py", ".md", ".json", ".txt", ".sh", ".bat"}:
            text = path.read_text(encoding="utf-8", errors="ignore")
            if SECRET_RE.search(text):
                problems.append(f"possible secret in: {rel}")
    manifest = (ROOT / "manifest.json").read_text(encoding="utf-8")
    if '"source": "device"' not in manifest:
        problems.append("manifest: vendor/vbmeta must be device-source")
    check_zips(problems)
    check_assembled(problems)
    check_local_packages(problems)
    if problems:
        print("\n".join("NG: " + p for p in problems))
        return 1
    print("publish check OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
