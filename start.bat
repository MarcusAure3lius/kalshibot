@echo off
title kalbot
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo Python wasn't found. Install it from https://www.python.org/downloads/
  echo and tick "Add python.exe to PATH" during setup, then run this again.
  pause
  exit /b
)
if not exist .venv (
  echo First run: setting things up. This takes a minute...
  python -m venv .venv
)
call .venv\Scripts\activate.bat
python updater.py --if-auto
:run
python -m pip install -q --disable-pip-version-check -r requirements.txt
python app.py
if %errorlevel%==3 goto run
pause
