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
echo assemble the public package with:
echo   py packaging\assemble_package.py --os windows --no-images ^
echo     --dist dist\MefesInstaller --out dist\MefesInstaller-windows
echo (no ROM images: system is downloaded, vendor/vbmeta come from
echo  the user's device. A local-only full package needs the
echo  explicit --local-full flag and must never be distributed.)
endlocal
