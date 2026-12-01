"""pi/speech_upload.py를 실제 Pi 프로그램처럼 가상 Pi에 붙여 검사 한 번을 끝까지 돌린다.

Pi 측정 프로그램이 할 일(세 줄)만 흉내 낸다: trial.start → prepare, trial.go → go,
trial.completed 직전 → finish. 마이크는 가짜 arecord(무음 wav를 쓰다가 SIGINT에 마무리)로 대신하고,
업로드는 urllib 대신 같은 서버(ASGI)로 보낸다. 받아 적기(Gemini)는 fake_transcribe가 대신한다.
"""

import asyncio
import importlib.util
import os
import stat
import sys
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.config import settings
from app.db import SessionLocal
from app.models import Condition, SessionStatus, TestSession, Trial, TrialStatus

from .fakes import GOOD_WALK, FakeDevices, Message
from .test_stt import fake_transcribe  # noqa: F401 - fixture

pytestmark = pytest.mark.skipif(os.name != "posix", reason="arecord 흉내는 POSIX에서만")

MODULE = Path(__file__).resolve().parents[2] / "pi" / "speech_upload.py"
FAKE_ARECORD = """#!{python}
import signal, sys, time, wave
if sys.argv[1] == "-l":
    print("card 3: ArrayUAC10 [ReSpeaker 4 Mic Array (UAC1.0)], device 0: USB Audio [USB Audio]")
    sys.exit()
stop = []
signal.signal(signal.SIGINT, lambda *_: stop.append(1))
w = wave.open(sys.argv[-1], "wb"); w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
while not stop:
    w.writeframes(b"\\x10\\x00" * 1600); time.sleep(0.1)
w.close()
"""
# 측정 프로그램이 보내던 걷기 결과(단어 수를 세지 않음). speech_upload는 모듈이 채운다
PI_WALK: dict[str, Message] = {c: {k: v for k, v in GOOD_WALK[c].items() if k != "word_count"} for c in GOOD_WALK}


@pytest.fixture
def speech_upload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    arecord = tmp_path / "arecord"
    arecord.write_text(FAKE_ARECORD.format(python=sys.executable))
    arecord.chmod(arecord.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("MIC_DEVICE", raising=False)
    spec = importlib.util.spec_from_file_location("speech_upload", MODULE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "TAIL_SECONDS", 0.2)
    return module


class PiProgram(FakeDevices):
    """가상 Pi에 녹음 모듈을 세 줄로 붙인 것. 팀원 측정 프로그램이 할 일과 같다."""

    def __init__(self, rec) -> None:  # type: ignore[no-untyped-def]
        super().__init__()
        self.rec = rec

    def _pi_frame(self, msg: Message) -> None:
        payload = msg["payload"]
        if msg["type"] == "trial.start":
            self.rec.prepare(payload["trial_id"], payload["condition"])  # 1)
        elif msg["type"] == "trial.go":
            self.rec.go(payload["trial_id"])  # 2)
        elif msg["type"] == "trial.abort":
            self.rec.cancel()
        super()._pi_frame(msg)

    async def send(self, device: str, type_: str, payload: Message | None = None, reply_to: str | None = None) -> None:
        if device == "pi" and type_ == "trial.completed":
            await asyncio.sleep(0.3)  # 걷는 동안 녹음이 쌓이게
            payload = self.rec.finish(payload)  # 3)
        await super().send(device, type_, payload, reply_to)


async def test_pi_module_records_uploads_and_server_scores(
    speech_upload,
    client: AsyncClient,
    fake_transcribe: list[str],  # type: ignore[no-untyped-def]  # noqa: F811
) -> None:
    fake_transcribe += ["사자, 호랑이, 뱀, 얼룩말, 북극곰", "100, 97, 94, 66, 28, 32, 58"]
    loop = asyncio.get_running_loop()
    uploads: list[tuple[str, int, str]] = []

    def upload(self, path: str, audio: bytes) -> None:  # type: ignore[no-untyped-def]
        # 모듈의 백그라운드 스레드에서 불린다. 같은 서버로 보낸다
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "audio/wav"}
        res = asyncio.run_coroutine_threadsafe(client.post(path, content=audio, headers=headers), loop).result(10)
        uploads.append((path, res.status_code, audio[:4].decode()))

    speech_upload.TrialRecorder._upload = upload
    rec = speech_upload.TrialRecorder(server="http://test", token=settings.pi_token)
    assert rec.device == "plughw:3,0"  # ReSpeaker를 이름으로 찾음

    devices = PiProgram(rec)
    devices.walk = PI_WALK
    try:
        await devices.send("pi", "rfid.scanned", {"tag": "RFID-A-0001"})
        await asyncio.wait_for(devices.temi.wait_for("temi.show", lambda m: m["payload"].get("screen") == "idle"), 30)
    finally:
        await devices.drain()

    # 동물·숫자 걷기만 녹음해 올렸고, 그냥 걷기는 올리지 않았다
    assert [(p.split("/")[-1], s, h) for p, s, h in uploads] == [("speech", 200, "RIFF")] * 2
    async with SessionLocal() as db:
        session = await db.scalar(select(TestSession).order_by(TestSession.id.desc()))
        assert session is not None
        trials = {t.condition: t for t in (await db.scalars(select(Trial).where(Trial.session_id == session.id))).all()}
    assert session.status == SessionStatus.COMPLETED
    assert all(t.status == TrialStatus.VALID for t in trials.values())
    assert trials[Condition.SINGLE].word_count is None and trials[Condition.SINGLE].transcript is None
    assert (trials[Condition.ANIMALS].word_count, trials[Condition.ANIMALS].transcript) == (
        5,
        "사자, 호랑이, 뱀, 얼룩말, 북극곰",
    )
    assert (trials[Condition.COUNTDOWN].word_count, trials[Condition.COUNTDOWN].error_count) == (7, 4)
