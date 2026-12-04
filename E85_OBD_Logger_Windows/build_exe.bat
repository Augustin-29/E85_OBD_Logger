@echo off
cd /d "%~dp0"
echo === Compilation E85_OBD_Logger.exe v2.0 (PyQt6 + J2534 SM2 Pro + BLE + USB + Wi-Fi) ===
python -m pip install --upgrade -r requirements.txt pyinstaller
if errorlevel 1 (
    echo Echec installation des dependances.
    pause
    exit /b 1
)
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
    --icon "assets\e85_icon.ico" ^
    --add-data "assets;assets" ^
    --add-data "bridge32\sm2_bridge32.exe;bridge32" ^
    --collect-submodules bleak ^
    --name E85_OBD_Logger app.py
if errorlevel 1 (
    echo Echec compilation PyInstaller.
    pause
    exit /b 1
)
echo.
echo [OK] Executable genere dans : %~dp0dist\E85_OBD_Logger.exe
echo Vous pouvez televerser ce .exe directement dans GitHub Releases (depot public).
pause
