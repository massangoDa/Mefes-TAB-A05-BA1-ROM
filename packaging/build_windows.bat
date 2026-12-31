@echo off
rem Build Mefes Installer for Windows (onedir) and assemble the package.
rem Run from mefes\installer\. Needs: Python 3, PySide6, PyInstaller
rem (py -m pip install -r packaging\requirements-build.txt).
rem NOTE: not yet verified on a real Windows machine.
setlocal
cd /d "%~dp0.."
py -m PyInstaller --noconfirm packaging\mefes_installer.spec
if errorlevel 1 exit /b 1
echo built: dist\MefesInstaller\MefesInstaller.exe
echo assemble with:
echo   py packaging\assemble_package.py --os windows ^
echo     --dist dist\MefesInstaller --out dist\MefesInstaller-windows ^
echo     --image-map images/system.img=..\system-mefes13-avb19.img ^
echo     --image-map images/vendor.img=..\vendor-mefes13-v3.img ^
echo     --image-map images/vbmeta.img=..\..\backup-20261231-1550\partitions\vbmeta.img
endlocal
