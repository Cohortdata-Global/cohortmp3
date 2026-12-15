@echo off
REM CohortMP3 Collection Platform - one-click launcher (Windows)
cd /d "%~dp0"
where ffmpeg >nul 2>nul
if errorlevel 1 (
  echo Installing ffmpeg...
  winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements
  echo Close this window and double-click run.bat again so ffmpeg is found.
  pause
  exit /b
)
where python >nul 2>nul
if errorlevel 1 (
  echo Please install Python 3.9+ from https://python.org  ^(tick "Add python.exe to PATH"^)
  pause
  exit /b
)
if not exist .venv python -m venv .venv
call .venv\Scripts\activate.bat
python -m pip -q install --upgrade pip
pip -q install -r requirements.txt
if not exist .env (
  copy .env.example .env >nul
  echo Created .env - add your name, initials and API keys, then run again.
  notepad .env
  exit /b
)
findstr /r "^DEEPGRAM_API_KEY=.." .env >nul || pip -q install -r requirements-whisper.txt
start "" http://localhost:8765
python app.py
pause
