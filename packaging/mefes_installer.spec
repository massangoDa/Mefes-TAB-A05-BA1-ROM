# PyInstaller spec for Mefes Installer (Windows + Linux, onedir).
#
# onedir, not onefile: manifest.json / images/ / apps/ live next to
# the executable in the package folder and are read from there.
# Google platform-tools and USB drivers are NOT bundled (Android SDK
# License redistribution restriction); the installer fetches pinned
# official copies into the per-user cache on first run
# (drivers/artifacts.py).
#
# Build (from mefes/installer/):
#   Linux:   python3 -m PyInstaller packaging/mefes_installer.spec
#   Windows: py -m PyInstaller packaging\mefes_installer.spec
# Output: dist/Mefes/  (assemble_package.py adds the rest)
import sys
from pathlib import Path

installer_dir = Path(SPECPATH).parent

a = Analysis(
    [str(installer_dir / "mefes_installer.py")],
    pathex=[str(installer_dir)],
    binaries=[],
    datas=[],
    hiddenimports=["hidden_process", "bootseq", "drivers", "drivers.artifacts",
                   "drivers.platform_support", "drivers.windows_drivers",
                   "drivers.linux_udev"],
    hookspath=[],
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Mefes",
    icon=str(installer_dir / "packaging" /
             ("mefes.ico" if sys.platform == "win32" else "mefes.png")),
    debug=False,
    strip=False,
    upx=False,
    console=False,  # GUI; --plan/--selftest still print via stdout
    disable_windowed_traceback=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="Mefes",
)
