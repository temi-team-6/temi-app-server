# Pi 마이크 녹음 붙이기 (이중과제 받아 적기)

Pi는 **녹음해서 올리기만** 하고, 받아 적기·채점은 서버가 한다(Gemini). 걸음 측정(YOLO-Pose)에 부담이 없도록
녹음은 `arecord` 별도 프로세스(`nice 19`), 업로드는 백그라운드 스레드에서 한다. 설치할 파이썬 패키지는 없다.

```
 서버 ──trial.start──▶ Pi   rec.prepare(id, condition)   동물·숫자 걷기면 녹음 준비
 서버 ──trial.go─────▶ Pi   rec.go(id)                   녹음 시작 (arecord)
                       Pi   끝선 통과
 서버 ◀─trial.completed─ Pi payload = rec.finish(payload) 녹음 멈춤 + speech_upload: true
 서버 ◀─POST /api/trials/{id}/speech── (백그라운드)         녹음 파일 올림 → 서버가 받아 적고 채점
```

## 1. 마이크 확인 (ReSpeaker Mic Array v3.0)

```bash
sudo apt install -y alsa-utils
arecord -l                         # ReSpeaker / ArrayUAC10 카드가 보여야 함
python3 pi/speech_upload.py --test 5   # 5초 녹음 → test.wav, 소리 크기 출력
aplay test.wav                     # 들어 보기
```

카드를 못 찾으면 `MIC_DEVICE=plughw:<카드번호>,0` 환경변수로 직접 지정한다.

## 2. 기존 Pi 프로그램에 세 줄 붙이기

`speech_upload.py`를 Pi 프로그램 폴더에 복사하고:

```python
from speech_upload import TrialRecorder

rec = TrialRecorder(server="https://temi.hylink.kr", token=PI_TOKEN)  # 웹소켓에 쓰는 그 Pi 토큰

# 서버 메시지를 받는 곳
if msg["type"] == "trial.start":
    rec.prepare(msg["payload"]["trial_id"], msg["payload"]["condition"])
elif msg["type"] == "trial.go":
    rec.go(msg["payload"]["trial_id"])
elif msg["type"] == "trial.abort":
    rec.cancel()

# trial.completed 를 보내기 직전
payload = rec.finish(payload)   # 동물·숫자 걷기면 speech_upload: true, word_count: null 로 바뀜
send("trial.completed", payload)
```

- 그냥 걷기(`single`)는 녹음하지 않고 payload도 그대로다.
- `finish()`는 바로 돌아온다. 끝선 뒤 3초 더 녹음하고(하던 말을 마저 하도록) 업로드하는 건 백그라운드에서 한다.
- 녹음 파일은 업로드 뒤 지운다(원본을 남기지 않음).
- 업로드가 실패해도 측정 프로그램은 멈추지 않는다. 서버는 20초 기다린 뒤 단어 수 없이 판정한다.

## 3. 확인

- 서버 로그 또는 트윈 화면(`/twin/`)에 `trial.speech`가 찍히고, 보호자 앱의 검사 상세에 "실제로 한 말"이 나오면 끝.
- 서버 `.env`에 `GEMINI_API_KEY`가 없으면 업로드가 503이다.

PC에서 ReSpeaker로 1~5m 걸으며 시험한 결과: 숫자 세기는 다 맞음, 동물 이름 27개 중 25개, 일부러 틀린 숫자도 고치지 않고 그대로 받아 적음.
