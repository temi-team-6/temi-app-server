"""Pi 쪽 이중과제 녹음·업로드 모듈 (표준 라이브러리만 씀, 설치할 것 없음).

걸음 측정(YOLO-Pose)에 부담을 주지 않도록 녹음은 arecord 별도 프로세스가 하고,
업로드는 백그라운드 스레드가 한다. 받아 적기와 채점은 서버(Gemini)가 한다.

기존 Pi 프로그램에 붙이는 곳은 세 군데다 (pi/README.md 참고):

    rec = TrialRecorder(server="https://temi.hylink.kr", token=PI_TOKEN)

    # 1) trial.start 를 받았을 때
    rec.prepare(payload["trial_id"], payload["condition"])
    # 2) trial.go 를 받았을 때
    rec.go(payload["trial_id"])
    # 3) trial.completed 를 보내기 직전 (payload 를 고쳐서 보냄)
    payload = rec.finish(payload)
    # (trial.abort 를 받으면) rec.cancel()

혼자 시험하기:  python3 speech_upload.py --test 5     (5초 녹음해서 test.wav 로 저장, 소리 크기 출력)
"""

import argparse
import logging
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import wave

log = logging.getLogger("speech_upload")

# ReSpeaker 를 이름으로 찾는다. 다른 마이크면 MIC_DEVICE=plughw:2,0 처럼 환경변수로 준다.
DEFAULT_DEVICE = os.environ.get("MIC_DEVICE", "")
RATE = 16000
MAX_SECONDS = 40  # trial.go 뒤 15초 안에 끝나야 하므로 넉넉히. 안 멈춰도 이 뒤엔 저절로 끝난다
TAIL_SECONDS = 3.0  # 끝선을 넘은 뒤에도 하던 말을 마저 하므로(1초면 끝 단어들이 잘림) 조금 더 녹음


def find_respeaker() -> str:
    """`arecord -l` 에서 ReSpeaker 카드 번호를 찾아 plughw:N,0 을 돌려준다. 없으면 기본 장치."""
    if DEFAULT_DEVICE:
        return DEFAULT_DEVICE
    try:
        out = subprocess.run(["arecord", "-l"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return "default"
    for line in out.splitlines():
        if line.startswith("card ") and ("ReSpeaker" in line or "ArrayUAC" in line or "SEEED" in line.upper()):
            return f"plughw:{line.split()[1].rstrip(':')},0"
    return "default"


class TrialRecorder:
    def __init__(self, server: str, token: str, device: str | None = None):
        self.server = server.rstrip("/")
        self.token = token
        self.device = device or find_respeaker()
        self.enabled = shutil.which("arecord") is not None
        if not self.enabled:
            log.warning("arecord 가 없어 녹음하지 않음 (sudo apt install alsa-utils)")
        self._trial_id: int | None = None
        self._talking = False
        self._proc: subprocess.Popen | None = None
        self._path: str | None = None
        log.info("mic device: %s", self.device)

    # 1) trial.start
    def prepare(self, trial_id: int, condition: str) -> None:
        self.cancel()
        self._trial_id = trial_id
        self._talking = condition in ("animals", "countdown")

    # 2) trial.go
    def go(self, trial_id: int) -> None:
        if not (self.enabled and self._talking and trial_id == self._trial_id):
            return
        fd, self._path = tempfile.mkstemp(prefix=f"trial{trial_id}_", suffix=".wav")
        os.close(fd)
        cmd = ["arecord", "-q", "-D", self.device, "-f", "S16_LE", "-r", str(RATE), "-c", "1",
               "-d", str(MAX_SECONDS), self._path]
        try:
            # nice 19: 녹음은 CPU 를 거의 안 쓰지만 YOLO 보다 항상 뒤로
            self._proc = subprocess.Popen(["nice", "-n", "19", *cmd], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except OSError as e:
            log.warning("녹음 시작 실패: %s", e)
            self._proc = None

    # 3) trial.completed 직전
    def finish(self, payload: dict) -> dict:
        """녹음을 멈추고 업로드를 백그라운드로 보낸다. trial.completed payload 에 speech_upload 를 채워 돌려준다."""
        trial_id = payload.get("trial_id")
        if self._proc is None or trial_id != self._trial_id:
            return payload  # 녹음이 없으면 지금까지처럼 보낸다(서버가 기다리지 않음)
        proc, path = self._proc, self._path
        self._proc = self._path = None
        threading.Thread(target=self._stop_and_upload, args=(proc, path, trial_id), daemon=True).start()
        return {**payload, "speech_upload": True, "word_count": None, "error_count": None}

    def cancel(self) -> None:
        """trial.abort 를 받았거나 새 trial 이 시작될 때. 녹음을 버린다."""
        if self._proc is not None:
            self._proc.terminate()
            self._proc.wait(timeout=3)
        if self._path and os.path.exists(self._path):
            os.remove(self._path)
        self._proc = self._path = None

    def _stop_and_upload(self, proc: subprocess.Popen, path: str, trial_id: int) -> None:
        try:
            time.sleep(TAIL_SECONDS)
            proc.send_signal(signal.SIGINT)  # SIGINT 면 arecord 가 wav 헤더를 마무리하고 끝낸다
            proc.wait(timeout=3)
            with open(path, "rb") as f:
                audio = f.read()
            if len(audio) <= 44:
                log.warning("trial %s: 녹음이 비어 있음 (%s)", trial_id, proc.stderr.read().decode(errors="ignore")[:200])
                return
            self._upload(f"/api/trials/{trial_id}/speech", audio)
        except Exception:  # noqa: BLE001 - 업로드 실패가 측정 프로그램을 멈추면 안 된다
            log.exception("trial %s: 녹음 업로드 실패", trial_id)
        finally:
            if os.path.exists(path):
                os.remove(path)  # 녹음 원본은 남기지 않는다

    def _upload(self, path: str, audio: bytes) -> None:
        req = urllib.request.Request(
            self.server + path, data=audio, method="POST",
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "audio/wav"},
        )
        for attempt in (1, 2):
            try:
                with urllib.request.urlopen(req, timeout=40) as res:
                    log.info("%s -> %s %s", path, res.status, res.read(300).decode(errors="ignore"))
                    return
            except urllib.error.HTTPError as e:
                log.warning("%s -> %s %s", path, e.code, e.read(200).decode(errors="ignore"))
                if e.code < 500:
                    return  # 400/403/404 는 다시 보내도 같다
            except (urllib.error.URLError, TimeoutError) as e:
                log.warning("%s 연결 실패(%s번째): %s", path, attempt, e)
            time.sleep(1)


def _test(seconds: int) -> None:
    device = find_respeaker()
    print(f"마이크: {device}  ({seconds}초 녹음합니다. 말해 보세요)")
    subprocess.run(["arecord", "-q", "-D", device, "-f", "S16_LE", "-r", str(RATE), "-c", "1",
                    "-d", str(seconds), "test.wav"], check=True)
    with wave.open("test.wav") as w:
        frames = w.readframes(w.getnframes())
    samples = [int.from_bytes(frames[i:i + 2], "little", signed=True) for i in range(0, len(frames), 2)]
    peak = max((abs(s) for s in samples), default=0)
    print(f"test.wav 저장. 길이 {len(samples) / RATE:.1f}초, 최대 크기 {peak} / 32767")
    print("너무 작으면(1000 미만) 마이크 장치가 틀렸을 수 있어요. `arecord -l` 로 확인하세요.")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    p = argparse.ArgumentParser()
    p.add_argument("--test", type=int, metavar="SECONDS", help="녹음만 해 보고 test.wav 로 저장")
    a = p.parse_args()
    if a.test:
        _test(a.test)
    else:
        p.print_help()
