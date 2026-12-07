@echo off
rem Double-click to export calls, messages and voicemail from an iPhone backup.
cd /d "%~dp0"
where python >nul 2>nul || (
    echo Python is not installed. Install it from https://www.python.org/downloads/
    echo and tick "Add python.exe to PATH" during setup, then run this again.
    echo.
    pause
    exit /b 1
)
python -c "import iphone_backup_decrypt" 2>nul || python -m pip install --quiet iphone_backup_decrypt
python -c "import imageio_ffmpeg" 2>nul || python -m pip install --quiet imageio-ffmpeg
python iphone_export.py %*
echo.
pause
