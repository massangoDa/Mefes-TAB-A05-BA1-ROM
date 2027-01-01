#!/usr/bin/env python3
"""Generate GitHub Release asset metadata from manifest.json.

Writes release-manifest.json (manifest + pinned Release URLs) and
SHA256SUMS.txt into the output dir. Does not copy or upload images.
Refuses forbidden redistributable names (platform-tools/drivers).
"""
from __future__ import annotations
import argparse, json, shutil, sys
from pathlib import Path

FORBIDDEN = ("platform-tools", "usb_driver", "adb", "fastboot")

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True, help="owner/name")
    ap.add_argument("--tag", required=True, help="e.g. v2.1-avb30")
    ap.add_argument("--manifest", default=str(Path(__file__).resolve().parent.parent / "manifest.json"))
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
    sums = []
    for image in manifest.get("images", []):
        if image.get("source") == "device":
            # vendor/vbmeta: proprietary, never redistributed.
            print(f"skip device-source image: {image['partition']}")
            continue
        name = Path(image["file"]).name
        if any(f in name for f in FORBIDDEN):
            print(f"refusing forbidden asset: {name}", file=sys.stderr); return 2
        image["url"] = (f"https://github.com/{args.repo}/releases/download/"
                        f"{args.tag}/{name}")
        sums.append(f"{image['sha256']}  {name}")
    # License material that must travel with the Release assets
    # (WebView APK is GPL-3.0 modified redistribution; system.img
    # carries GPL components). See NOTICE.md / WEBVIEW-REPACK.md.
    installer = Path(__file__).resolve().parent.parent
    for name in ("NOTICE.md", "SYSTEM-LICENSES.md",
                 "WEBVIEW-REPACK.md"):
        src = installer / name
        if src.is_file():
            shutil.copy2(src, out / name)
    licenses = installer / "licenses"
    if licenses.is_dir():
        shutil.copytree(licenses, out / "licenses",
                        dirs_exist_ok=True)
    (out / "release-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")
    print(f"release metadata written: {out} ({len(sums)} images)")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
