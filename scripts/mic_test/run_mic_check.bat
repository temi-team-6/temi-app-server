@echo off
rem Transcribe the recordings listed in truth.csv with the server's STT (Gemini) and score them.
rem Needs: Docker Desktop running, GEMINI_API_KEY in temi-app-server\.env
set HERE=%~dp0
cd /d "%HERE%..\.."
docker compose run --rm --no-deps -e PYTHONPATH=/app -v "%HERE:~0,-1%:/rec" api python /rec/check.py
pause
