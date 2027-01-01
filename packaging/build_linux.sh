#!/bin/sh
# Build Mefes Installer for Linux (onedir) and assemble the package.
# Run from mefes/installer/.  Needs: python3, PySide6, PyInstaller
# (pip install -r packaging/requirements-build.txt).
set -eu
cd "$(dirname "$0")/.."
python3 -m PyInstaller --noconfirm packaging/mefes_installer.spec
echo "built: dist/MefesInstaller/MefesInstaller"
echo "assemble the public package with:"
echo "  python3 packaging/assemble_package.py --os linux --no-images \\"
echo "    --dist dist/MefesInstaller --out dist/MefesInstaller-linux"
echo "(no ROM images: system is downloaded, vendor/vbmeta come from"
echo " the user's device. A local-only full package needs the"
echo " explicit --local-full flag and must never be distributed.)"
