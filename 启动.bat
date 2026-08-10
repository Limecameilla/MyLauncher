@echo off
cd /d "%~dp0"

echo ============================================
echo   Minecraft Launcher
echo ============================================

set "VENV_PY=.venv\Scripts\python.exe"

if exist "%VENV_PY%" goto :run

echo First run: preparing Python environment (need internet, a few minutes)...
where python >nul 2>nul
if errorlevel 1 (
    echo Python not found. Please install Python 3.9+ first.
    echo Download: https://www.python.org/downloads/
    pause
    exit /b 1
)

python -m venv .venv
if errorlevel 1 (
    echo Failed to create virtual environment.
    pause
    exit /b 1
)

"%VENV_PY%" -m pip install --upgrade pip
"%VENV_PY%" -m pip install -r requirements.txt
if errorlevel 1 (
    echo Failed to install dependencies. Please check your network.
    pause
    exit /b 1
)

:run
"%VENV_PY%" main.py
if errorlevel 1 (
    echo.
    echo Program exited with error. See logs folder for details.
    pause
)
