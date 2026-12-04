@echo off
cd /d "%~dp0"
echo === Installation des dependances E85 OBD Logger (USB/COM + Bluetooth BLE) ===
python -m pip install --upgrade -r requirements.txt
if errorlevel 1 (
    echo Echec installation. Verifiez votre connexion Internet.
    pause
    exit /b 1
)
echo.
echo [OK] pyserial et bleak sont installes. Vous pouvez lancer launch_logger.bat !
pause
