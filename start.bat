@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\activate.bat" (
    call setup.bat
    if errorlevel 1 exit /b 1
)

call ".venv\Scripts\activate.bat"
python -c "import PySide6" >nul 2>nul
if errorlevel 1 (
    call setup.bat
    if errorlevel 1 exit /b 1
    call ".venv\Scripts\activate.bat"
)
python main.py
endlocal
