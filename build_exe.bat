@echo off
cd /d "%~dp0"
echo === Compilation E85_OBD_Logger.exe (PyInstaller --onefile --windowed) ===
python -m pip install --upgrade pyserial pyinstaller
if errorlevel 1 (
    echo Echec installation des dependances.
    pause
    exit /b 1
)
python -m PyInstaller --noconfirm --clean --onefile --windowed --name E85_OBD_Logger app.py
if errorlevel 1 (
    echo Echec compilation PyInstaller.
    pause
    exit /b 1
)
echo.
echo [OK] Executable genere dans : %~dp0dist\E85_OBD_Logger.exe
echo Vous pouvez televerser ce .exe directement dans GitHub Releases (depot public).
pause
