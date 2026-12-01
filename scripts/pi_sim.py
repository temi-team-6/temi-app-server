"""시연·판정 시험용 '녹음 파일로 걷는 Pi'. 실제 Pi 자리에 붙어 검사 한 번을 진행한다.

진짜 Pi처럼 /ws/device 에 Pi 토큰으로 붙고, pi/speech_upload.py 를 그대로 써서 녹음 대신 준비한 파일을
올린다. Temi 는 트윈의 가상 Temi 를 쓴다(요양사 계정으로 자동으로 켠다). 서버 .env 에 GEMINI_API_KEY 필요.

    scripts\\pi_sim.bat                         (기본: 1m 녹음으로 통과하는 검사)
    docker compose run --rm --no-deps -v ./scripts:/scripts -v ./pi:/pi -v <녹음 폴더>:/rec api \\
        python /scripts/pi_sim.py --animals silent,/rec/a.wav --countdown /rec/c.wav

--animals, --countdown 은 시도 순서대로 쉼표로 여러 개. silent 는 말소리 없는 녹음(단어 0개 → 다시 걷기 판정).
마지막 파일은 시도가 남으면 계속 쓴다. 걸음 결과는 보통 속도(--speed)로 지어낸다.
"""

import argparse
import asyncio
import json
import logging
import sys
import threading
import urllib.error
import urllib.request
import wave
from io import BytesIO
from pathlib import Path

import websockets

sys.path.insert(0, "/pi")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pi"))
from speech_upload import TrialRecorder  # noqa: E402

log = logging.getLogger("pi_sim")


def silent_wav(seconds: float = 3.0) -> bytes:
    buf = BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * int(16000 * seconds))
    return buf.getvalue()


class FileRecorder(TrialRecorder):
    """마이크 대신 파일을 '녹음'으로 쓴다. 업로드·payload 처리는 실제 모듈 그대로."""

    def __init__(self, server: str, token: str, clips: dict[str, list[str]]):
        quiet = logging.getLogger("speech_upload")
        level = quiet.level
        quiet.setLevel(
            logging.ERROR
        )  # 'arecord 없음' 경고는 파일로 녹음하므로 상관없다
        super().__init__(server, token, device="file")
        quiet.setLevel(level)
        self.enabled = True
        self.clips = {c: list(v) for c, v in clips.items()}
        self._condition: str | None = None
        self._clip: str | None = None

    def prepare(self, trial_id: int, condition: str) -> None:
        super().prepare(trial_id, condition)
        self._condition = condition

    def go(self, trial_id: int) -> None:
        if self._talking and trial_id == self._trial_id:
            queue = self.clips[self._condition or ""]
            self._clip = queue.pop(0) if len(queue) > 1 else queue[0]
            log.info(
                "trial %s (%s): '녹음' = %s", trial_id, self._condition, self._clip
            )

    def finish(self, payload: dict) -> dict:
        if self._clip is None or payload.get("trial_id") != self._trial_id:
            return payload
        clip, self._clip = self._clip, None
        audio = silent_wav() if clip == "silent" else Path(clip).read_bytes()
        trial_id = payload["trial_id"]
        threading.Thread(
            target=self._upload,
            args=(f"/api/trials/{trial_id}/speech", audio),
            daemon=True,
        ).start()
        return {
            **payload,
            "speech_upload": True,
            "word_count": None,
            "error_count": None,
        }


def turn_on_virtual_temi(server: str, username: str, password: str) -> None:
    def call(path: str, body: dict, token: str | None = None) -> dict:
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(
            server + path, json.dumps(body).encode(), headers, method="POST"
        )
        with urllib.request.urlopen(req, timeout=10) as res:
            return json.loads(res.read() or b"{}")

    token = call("/api/auth/login", {"username": username, "password": password})[
        "access_token"
    ]
    try:
        call("/api/twin/devices/temi", {"virtual": True}, token)
        log.info("가상 Temi 켬")
    except urllib.error.HTTPError as e:
        log.info(
            "가상 Temi를 켜지 못함(%s): %s — 실제 Temi가 붙어 있으면 그걸 씀",
            e.code,
            e.read(200).decode(errors="ignore"),
        )


async def run(args: argparse.Namespace) -> None:
    clips = {"animals": args.animals.split(","), "countdown": args.countdown.split(",")}
    rec = FileRecorder(args.server, args.token, clips)
    url = args.server.replace("http", "ws", 1) + f"/ws/device?token={args.token}"
    async with websockets.connect(url) as ws:

        async def send(type_: str, payload: dict) -> None:
            log.info("-> %s %s", type_, payload)
            await ws.send(json.dumps({"type": type_, "payload": payload}))

        async def walk(trial_id: int) -> None:
            await asyncio.sleep(args.walk_s)
            payload = {
                "trial_id": trial_id,
                "speed_mps": args.speed,
                "duration_s": round(4 / args.speed, 2),
                "stopped": False,
                "max_persons": 1,
                "min_confidence": 0.9,
                "word_count": None,
                "error_count": None,
                "early_start": False,
                "raw": {"source": "pi_sim"},
            }
            await send("trial.completed", rec.finish(payload))  # 3)

        await send("rfid.scanned", {"tag": args.tag})
        walked = False
        while True:
            try:
                raw = await asyncio.wait_for(
                    ws.recv(), timeout=args.idle_s if walked else None
                )
            except TimeoutError:
                log.info(
                    "%s초 동안 서버가 더 시키지 않아 끝냄. 앱에서 검사 기록을 확인하세요",
                    args.idle_s,
                )
                return
            msg = json.loads(raw)
            type_, payload = msg["type"], msg.get("payload", {})
            if type_ == "trial.start":
                log.info("<- %s", msg)
                rec.prepare(payload["trial_id"], payload["condition"])  # 1)
                await asyncio.sleep(1)
                await send("trial.ready", {"trial_id": payload["trial_id"]})
            elif type_ == "trial.go":
                rec.go(payload["trial_id"])  # 2)
                walked = True
                asyncio.create_task(walk(payload["trial_id"]))
            elif type_ == "trial.abort":
                log.info("<- %s", msg)
                rec.cancel()
            elif type_ in ("session.ended", "error"):
                log.info("<- %s", msg)
            elif type_ == "game.start":
                log.info(
                    "<- 게임 시작(%s) — pi_sim은 게임을 하지 않음. 트윈에서 끝내세요",
                    payload,
                )


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(message)s",
        datefmt="%H:%M:%S",
    )
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default="http://api:8000")
    ap.add_argument("--token", default="dev-pi-token")
    ap.add_argument("--tag", default="RFID-A-0001")
    ap.add_argument("--animals", required=True)
    ap.add_argument("--countdown", required=True)
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument(
        "--walk-s",
        type=float,
        default=4.0,
        help="출발 신호부터 끝선까지 걸리는 척하는 시간",
    )
    ap.add_argument(
        "--idle-s", type=float, default=45.0, help="걷기 뒤 이 시간 동안 조용하면 끝냄"
    )
    ap.add_argument(
        "--staff", default="staff1:temi1234", help="가상 Temi를 켤 요양사 계정"
    )
    args = ap.parse_args()
    user, _, pw = args.staff.partition(":")
    turn_on_virtual_temi(args.server, user, pw)
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
