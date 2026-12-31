#!/bin/sh
# Build Mefes Installer for Linux (onedir) and assemble the package.
# Run from mefes/installer/.  Needs: python3, PySide6, PyInstaller
# (pip install -r packaging/requirements-build.txt).
set -eu
cd "$(dirname "$0")/.."
python3 -m PyInstaller --noconfirm packaging/mefes_installer.spec
echo "built: dist/MefesInstaller/MefesInstaller"
echo "assemble with:"
echo "  python3 packaging/assemble_package.py --os linux \\"
echo "    --dist dist/MefesInstaller --out dist/MefesInstaller-linux \\"
echo "    --image-map images/system.img=../system-mefes13-avb30.img \\"
echo "    --image-map images/vendor.img=../vendor-mefes13-v4.img \\"
echo "    --image-map images/vbmeta.img=../../backup-20261231-1550/partitions/vbmeta.img"
