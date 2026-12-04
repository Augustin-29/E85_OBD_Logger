@echo off
cd /d "%~dp0"
python app.py
if errorlevel 1 (
    echo.
    echo Erreur de lancement. Installez pyserial si besoin : pip install -r requirements.txt
    pause
)
