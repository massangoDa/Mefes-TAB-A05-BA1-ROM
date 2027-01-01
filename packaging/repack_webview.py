#!/usr/bin/env python3
"""Repack the official Cromite System WebView APK for Mefes.

Modification (see ../WEBVIEW-REPACK.md): remove the 32-bit
armeabi-v7a native libraries, strip the upstream signature,
zipalign, and re-sign with the Mefes overlay key so the APK
matches the in-image WebView stub. No other entry is touched.

The upstream SHA-256 is verified first; a mismatch aborts.
"""
from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

UPSTREAM_SHA256 = (
    "dcb233a86d58ca922f8aa08dd4216c9158450866286d727a1358e502e935baa3")
REMOVE_PREFIXES = ("lib/armeabi-v7a/", "META-INF/")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--upstream", required=True,
                    help="official arm64_SystemWebView.apk")
    ap.add_argument("--keystore", required=True)
    ap.add_argument("--ks-pass", required=True)
    ap.add_argument("--ks-alias", default="mefes-ov")
    ap.add_argument("--out", required=True)
    ap.add_argument("--build-tools", default=None,
                    help="dir containing zipalign/apksigner "
                         "(default: PATH)")
    ap.add_argument("--expect-sha256", default=UPSTREAM_SHA256,
                    help="upstream SHA-256 pin")
    args = ap.parse_args()

    upstream = Path(args.upstream)
    digest = sha256_file(upstream)
    if digest != args.expect_sha256:
        print(f"upstream SHA-256 mismatch: {digest} != "
              f"{args.expect_sha256}", file=sys.stderr)
        return 2

    def tool(name: str) -> str:
        if args.build_tools:
            return str(Path(args.build_tools) / name)
        found = shutil.which(name)
        if not found:
            print(f"{name} not found", file=sys.stderr)
            raise SystemExit(2)
        return found

    out = Path(args.out)
    unsigned = out.with_suffix(".unsigned.apk")
    aligned = out.with_suffix(".aligned.apk")
    removed = []
    with zipfile.ZipFile(upstream) as zin, \
            zipfile.ZipFile(unsigned, "w",
                            zipfile.ZIP_STORED) as zout:
        for info in zin.infolist():
            if info.filename.startswith(REMOVE_PREFIXES):
                removed.append(info.filename)
                continue
            zout.writestr(info, zin.read(info.filename))
    print("removed:", ", ".join(removed))

    subprocess.run([tool("zipalign"), "-f", "4",
                    str(unsigned), str(aligned)], check=True)
    subprocess.run([tool("apksigner"), "sign",
                    "--ks", args.keystore,
                    "--ks-pass", f"pass:{args.ks_pass}",
                    "--ks-key-alias", args.ks_alias,
                    "--out", str(out), str(aligned)], check=True)
    subprocess.run([tool("apksigner"), "verify", str(out)],
                   check=True)
    unsigned.unlink()
    aligned.unlink()
    print(f"repacked: {out} sha256={sha256_file(out)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
