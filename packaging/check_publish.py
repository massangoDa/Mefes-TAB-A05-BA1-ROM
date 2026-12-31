#!/usr/bin/env python3
"""Pre-publish check: required files, no secrets, no ROM/APK in tree.

Run from mefes/installer/. Exits nonzero on any problem. This is a
mechanical guard, not a license review.
"""
from __future__ import annotations
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REQUIRED = ["README.md", "LICENSE", "NOTICE.md", "manifest.json",
            "mefes_installer.py", "installer_core.py", ".gitignore"]
SKIP_DIRS = {"dist", "build", "backup-wizard", "__pycache__",
             ".venv-build", ".pytest_cache", "images", "apps", "cache"}
SECRET_RE = re.compile(
    r"(ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|AKIA[0-9A-Z]{16})")
FORBIDDEN_SUFFIX = {".img", ".apk", ".part"}


def main() -> int:
    problems = []
    for name in REQUIRED:
        if not (ROOT / name).is_file():
            problems.append(f"missing required file: {name}")
    for path in ROOT.rglob("*"):
        rel = path.relative_to(ROOT)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if path.is_file() and path.suffix in FORBIDDEN_SUFFIX:
            problems.append(f"forbidden file in repo tree: {rel}")
        if path.is_file() and path.suffix in {".py", ".md", ".json", ".txt", ".sh", ".bat"}:
            text = path.read_text(encoding="utf-8", errors="ignore")
            if SECRET_RE.search(text):
                problems.append(f"possible secret in: {rel}")
    manifest = (ROOT / "manifest.json").read_text(encoding="utf-8")
    if '"source": "device"' not in manifest:
        problems.append("manifest: vendor/vbmeta must be device-source")
    if problems:
        print("\n".join("NG: " + p for p in problems))
        return 1
    print("publish check OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
