#!/bin/bash
# CohortMP3 Collection Platform - one-click launcher (macOS / Linux)
set -e
cd "$(dirname "$0")"
if ! command -v ffmpeg >/dev/null; then
  if command -v brew >/dev/null; then echo "Installing ffmpeg..."; brew install ffmpeg
  else echo "Please install ffmpeg first (Mac: https://brew.sh then 'brew install ffmpeg')"; exit 1; fi
fi
command -v python3 >/dev/null || { echo "Please install Python 3.9+ from https://python.org"; exit 1; }
[ -d .venv ] || python3 -m venv .venv
. .venv/bin/activate
pip -q install --upgrade pip
pip -q install -r requirements.txt
[ -f .env ] || { cp .env.example .env; echo "Created .env - add your name, initials and API keys, then run again."; }
grep -q '^DEEPGRAM_API_KEY=..' .env || pip -q install -r requirements-whisper.txt
( sleep 2; open http://localhost:8765 2>/dev/null || xdg-open http://localhost:8765 2>/dev/null ) &
python app.py
