@echo off
rem Fake Pi: runs one walking test on the local server with the recordings in scripts\mic_test.
rem   pi_sim.bat        normal test (passes)
rem   pi_sim.bat retry  first animals walk is silent, so the server asks to walk it again
rem Needs: local server running (docker compose up -d), GEMINI_API_KEY and TWIN_ENABLED=true in .env
cd /d "%~dp0.."
set "ANIMALS=/scripts/mic_test/mic_1m_animals.wav"
if /i "%~1"=="retry" set "ANIMALS=silent,/scripts/mic_test/mic_1m_animals.wav"
docker compose run --rm --no-deps -v ./scripts:/scripts -v ./pi:/pi api python /scripts/pi_sim.py "--animals=%ANIMALS%" --countdown=/scripts/mic_test/mic_1m_countdown.wav --tag=RFID-A-0001
pause
