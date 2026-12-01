# 마이크 시험 (PC에서)

ReSpeaker를 PC에 꽂고, 걸으면서 녹음한 것을 서버와 같은 받아 적기(Gemini)로 채점해 본다. Pi에 붙이기 전에 마이크 성능만 따로 볼 때 쓴다.

1. `record.html`을 Chrome·Edge로 연다 → [마이크 목록 불러오기](ReSpeaker 자동 선택) → [저장할 폴더 고르기]로 이 폴더를 고른다.
2. 거리(1·3·5m)별로 동물 이름 / 100에서 3씩 빼기를 걸으며 녹음한다. 정지 뒤 1.2초 더 녹음하고, 녹음이 끊기면 "⚠ 끊김"이 뜬다.
3. 칸에 실제로 말한 내용을 적고 [정답 메모 저장] → `truth.csv` (형식은 `truth.example.csv`).
4. Docker Desktop을 켜고 `run_mic_check.bat` 실행. `.env`에 `GEMINI_API_KEY`가 있어야 한다.

녹음 파일과 `truth.csv`는 목소리라 git에 올리지 않는다(`.gitignore`).

2026-12-01 결과(ReSpeaker Mic Array v3.0, 걸으며): 숫자 세기는 1~4m 모두 정확, 동물 이름 27개 중 25개, 일부러 틀린 숫자(66, 28, 32, 58)도 고치지 않고 그대로 받아 적어 틀린 셈 4번으로 채점됨. Pi 4에서도 자동 인식(card 3)·녹음·받아 적기 확인.

## 판정까지 시험하기 (Pi 없이)

`scripts/pi_sim.bat`: 녹음 파일로 걷는 가짜 Pi가 로컬 서버에 붙어 검사 한 번을 진행한다(Temi는 트윈의 가상 Temi). 이 폴더의 `mic_1m_animals.wav`, `mic_1m_countdown.wav`를 쓴다. 끝나면 앱(어르신 A)의 검사 상세에서 결과를 본다.

- `pi_sim.bat` → 모두 통과
- `pi_sim.bat retry` → 첫 동물 걷기를 말소리 없는 녹음으로 보내 "다시 걸음 · 말소리가 거의 들리지 않음" 판정을 본다
