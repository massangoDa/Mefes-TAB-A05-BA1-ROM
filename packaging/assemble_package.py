#!/usr/bin/env python3
"""Assemble a distributable Mefes Installer folder.

Layout produced (per OS):
  MefesInstaller-<os>/
    MefesInstaller[.exe] + _internal/   (PyInstaller onedir output)
    manifest.json
    apps/               (optional bundled APKs; else fetched+SHA)
    README-crossplatform.md

Public packages carry NO ROM images (--no-images): system is
downloaded from the Release, vendor/vbmeta come from the user's own
device (manifest source: "device") and must never be redistributed.
Bundling device-source images is refused unless --local-full is given
explicitly; such a package is LOCAL ONLY and gets a warning file.

Deliberately NOT included: Google platform-tools, Google USB driver,
MediaTek VCOM driver.  The Android SDK License prohibits
redistributing SDK components / software incorporating them, and the
MTK driver is proprietary; the installer fetches pinned official
copies on first run (drivers/artifacts.py).  Image files are copied
only after SHA-256 verification against manifest.json.

Usage (public package):
  python3 packaging/assemble_package.py --os linux --no-images \
      --dist dist/MefesInstaller \
      --out dist/MefesInstaller-linux
Local-only full package (never distribute; device-source images
included) additionally needs --local-full and --image-map entries
pointing each manifest path at a build-tree file, e.g.
  --image-map images/system.img=../system-mefes13-avb19.img
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

INSTALLER_DIR = Path(__file__).resolve().parent.parent


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--os", required=True, choices=("linux", "windows"))
    ap.add_argument("--dist", required=True,
                    help="PyInstaller onedir output folder")
    ap.add_argument("--out", required=True)
    ap.add_argument("--manifest", default=str(INSTALLER_DIR / "manifest.json"))
    ap.add_argument("--image-map", action="append", default=[],
                    metavar="MANIFEST_PATH=SOURCE")
    ap.add_argument("--apps-dir", default=None,
                    help="optional folder of bundled APKs")
    ap.add_argument("--no-images", action="store_true",
                    help="public package: no ROM images "
                         "(system is downloaded, vendor/vbmeta "
                         "come from the user's device)")
    ap.add_argument("--local-full", action="store_true",
                    help="LOCAL ONLY: allow bundling device-source "
                         "images (vendor/vbmeta). The result must "
                         "never be distributed.")
    args = ap.parse_args()

    dist, out = Path(args.dist), Path(args.out)
    if not dist.is_dir():
        print(f"dist folder not found: {dist}", file=sys.stderr)
        return 2
    exe_name = "MefesInstaller.exe" if args.os == "windows" else "MefesInstaller"
    if not (dist / exe_name).is_file():
        print(f"{exe_name} not in {dist} (wrong OS build?)", file=sys.stderr)
        return 2
    # Guard the license rule mechanically: refuse to package Google
    # binaries even if someone dropped them into dist/.
    for forbidden in ("platform-tools", "usb_driver", "android_winusb.inf",
                      "adb", "adb.exe", "fastboot", "fastboot.exe",
                      "cdc-acm.inf"):
        if list(dist.rglob(forbidden)):
            print(f"refusing to bundle {forbidden}: fetched at runtime "
                  "from the official source instead", file=sys.stderr)
            return 2

    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    image_map = dict(item.split("=", 1) for item in args.image_map)

    # Guard the license rule mechanically: device-source images
    # (vendor/vbmeta extracted from a stock device) are proprietary
    # and must not enter a distributable package. Refuse before
    # touching --out unless the operator explicitly asked for a
    # local-only full package.
    if not args.no_images and not args.local_full:
        device_images = [img.get("file", "?")
                         for img in manifest.get("images", [])
                         if img.get("source") == "device"]
        if device_images:
            print("refusing to bundle device-source images "
                  f"{device_images}: they come from the user's own "
                  "device and must not be redistributed. Use "
                  "--no-images for a public package, or --local-full "
                  "for a local-only package that is never shared.",
                  file=sys.stderr)
            return 2

    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(dist, out)
    shutil.copy2(args.manifest, out / "manifest.json")
    readme = Path(__file__).parent / "README-crossplatform.md"
    if readme.is_file():
        shutil.copy2(readme, out / "README-crossplatform.md")
    for name in ("LICENSE", "NOTICE.md", "README.md",
                 "SYSTEM-LICENSES.md", "WEBVIEW-REPACK.md"):
        src = INSTALLER_DIR / name
        if src.is_file():
            shutil.copy2(src, out / name)
    # License texts for fetched/redistributed components, plus a
    # generated index for the binaries actually bundled in dist/.
    licenses = INSTALLER_DIR / "licenses"
    if licenses.is_dir():
        shutil.copytree(licenses, out / "licenses")
    collect = Path(__file__).parent / "collect_licenses.py"
    result = subprocess.run(
        [sys.executable, str(collect), "--dist", str(dist),
         "--out", str(out / "THIRD-PARTY-LICENSES")])
    if result.returncode != 0:
        print("license collection failed; refusing to package",
              file=sys.stderr)
        return 2

    for image in ([] if args.no_images else manifest.get("images", [])):
        rel = image["file"]
        source = Path(image_map.get(rel, INSTALLER_DIR / rel))
        if not source.is_file():
            print(f"image source missing: {rel} <- {source}",
                  file=sys.stderr)
            return 2
        digest = sha256_file(source)
        if digest != image["sha256"]:
            print(f"SHA-256 mismatch for {rel}: {digest} != "
                  f"{image['sha256']}", file=sys.stderr)
            return 2
        dest = out / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)
        print(f"image ok: {rel} ({source})")

    if args.local_full and not args.no_images:
        (out / "LOCAL-ONLY-DO-NOT-DISTRIBUTE.txt").write_text(
            "LOCAL ONLY - DO NOT DISTRIBUTE\n"
            "This package bundles device-source images (vendor/vbmeta) "
            "extracted from a stock device. They are proprietary and "
            "must never be shared, uploaded, or published.\n",
            encoding="utf-8")
        print("WARNING: local-only package with device-source images; "
              "do not distribute", file=sys.stderr)

    (out / "apps").mkdir(exist_ok=True)
    if args.apps_dir:
        for apk in Path(args.apps_dir).glob("*.apk"):
            shutil.copy2(apk, out / "apps" / apk.name)
            print(f"app bundled: {apk.name}")
    print(f"package assembled: {out} "
          f"({'no ROM images; ' if args.no_images else ''}"
          "platform-tools/drivers fetched on first run)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
