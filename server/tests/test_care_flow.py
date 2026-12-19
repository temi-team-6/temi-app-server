import asyncio
import time

from sqlalchemy import select

from app.agent import agent
from app.agent.core import ECHO_WINDOW_S
from app.db import SessionLocal
from app.hub import hub
from app.models import SessionStatus, TestSession

from .conftest import get_user
from .fakes import FakeDevices, FakeSocket, connect_app


async def start_first_walk(devices: FakeDevices, tag: str = "RFID-A-0001") -> None:
    await devices.send("pi", "rfid.scanned", {"tag": tag})
    await devices.pi.wait_for("trial.go")


async def current_session() -> TestSession:
    async with SessionLocal() as db:
        session = await db.scalar(select(TestSession).order_by(TestSession.id.desc()))
    assert session is not None
    return session


async def test_pi_mic_hearing_temi_is_ignored_but_participant_is_not(devices: FakeDevices) -> None:
    await start_first_walk(devices)

    await devices.send("pi", "speech.heard", {"text": "신호가 나면 평소 속도로 끝선까지 걸어가세요"})
    assert devices.pi.of_type("trial.abort") == []

    await devices.send("pi", "speech.heard", {"text": "다리가 아파요"})
    assert devices.pi.of_type("trial.abort")
    await devices.temi.wait_for("temi.ask")


def silent_temi() -> None:
    """say_done을 스스로 보내지 않는 Temi. 테스트가 언제 말을 끝냈는지 정한다."""
    hub.devices["temi"] = FakeSocket()  # type: ignore[assignment]


async def test_temi_line_is_echo_until_a_while_after_temi_finished_saying_it(devices: FakeDevices) -> None:
    silent_temi()
    now = [1000.0]
    agent._clock = lambda: now[0]
    try:
        line = await agent._temi("temi.say", {"text": "시작선에 서 주세요."})
        now[0] += ECHO_WINDOW_S + 3  # 앞 문장들에 밀려 보낸 지 한참 뒤에도 아직 말하는 중
        assert agent._is_temi_echo("시작선에 서 주세요")

        await devices.send("temi", "temi.say_done", reply_to=line)
        now[0] += ECHO_WINDOW_S - 1
        assert agent._is_temi_echo("시작점 앞에 서 주세요")
        now[0] += 2
        assert not agent._is_temi_echo("시작선에 서 주세요")
    finally:
        agent._clock = time.monotonic


async def test_one_misheard_sentence_of_a_longer_temi_line_is_echo(devices: FakeDevices) -> None:
    silent_temi()
    await agent._temi("temi.say", {"text": "시작선에 서 주세요. 신호가 나면 평소 속도로 끝선까지 걸어가세요."})

    assert agent._is_temi_echo("시작 전에 서 주세요.")
    assert not agent._is_temi_echo("다리가 아파요")


async def test_waiting_for_temi_to_be_quiet_needs_every_pending_line_finished(devices: FakeDevices) -> None:
    silent_temi()
    first = await agent._temi("temi.say", {"text": "네, 안녕하세요."})
    second = await agent._temi("temi.say", {"text": "준비되시면 시작선에서 기다려 주세요."})
    quiet = asyncio.create_task(agent._until_temi_quiet())

    await devices.send("temi", "temi.say_done", reply_to=first)
    assert second in agent._speaking and not quiet.done()
    await devices.send("temi", "temi.say_done", reply_to=second)
    await asyncio.wait_for(quiet, 1)


async def test_mild_pain_switches_to_seated_game(devices: FakeDevices) -> None:
    staff = connect_app(await get_user("staff1"))
    guardian = connect_app(await get_user("guardian_a"))
    await start_first_walk(devices)

    await devices.send("temi", "speech.heard", {"text": "다리가 아파"})
    assert devices.pi.of_type("trial.abort")
    await devices.temi.wait_for("temi.ask")

    await devices.send("temi", "speech.heard", {"text": "조금 아파요"})
    check = await staff.wait_for("request.created")
    game = await devices.temi.wait_for("temi.show", lambda m: m["payload"].get("screen") == "game")

    assert check["payload"]["topic"] == "pain_check"
    assert game["payload"]["game_type"] == "stroop"
    assert devices.pi.of_type("game.start") == []
    assert guardian.of_type("request.created") == []

    await devices.send("temi", "game.completed",
                       {"game_id": game["payload"]["game_id"], "rt_ms": [350, 420, 380], "correct": [True, True, False]})
    await devices.temi.wait_for("temi.show", lambda m: m["payload"].get("screen") == "idle")
    assert (await current_session()).status == SessionStatus.COMPLETED


async def test_severe_pain_calls_staff_in_order_then_alerts(devices: FakeDevices) -> None:
    staff = connect_app(await get_user("staff1"))
    await start_first_walk(devices)
    await devices.send("temi", "speech.heard", {"text": "아파"})
    await devices.temi.wait_for("temi.ask")

    await devices.send("temi", "speech.heard", {"text": "일어설 수가 없어"})
    first = await devices.temi.wait_for("temi.video_call")
    await devices.send("temi", "video_call.result", {"staff_id": first["payload"]["staff_id"], "answered": False})
    second = await devices.temi.wait_for("temi.video_call", lambda m: m["id"] != first["id"])
    await devices.send("temi", "video_call.result", {"staff_id": second["payload"]["staff_id"], "answered": False})
    await devices.temi.wait_for("temi.show", lambda m: m["payload"].get("screen") == "idle")

    assert [first["payload"]["name"], second["payload"]["name"]] == ["요양사 김", "요양사 이"]
    alerts = [m for m in staff.of_type("request.created") if m["payload"]["kind"] == "alert"]
    assert len(alerts) == 2 and all(a["payload"]["priority"] == "urgent" for a in alerts)
    session = await current_session()
    assert (session.status, session.end_reason) == (SessionStatus.ABORTED, "emergency_unanswered")


async def test_refusal_ends_session_and_tells_staff(devices: FakeDevices) -> None:
    staff = connect_app(await get_user("staff1"))
    await start_first_walk(devices)

    await devices.send("temi", "speech.heard", {"text": "오늘은 하기 싫어"})

    session = await current_session()
    assert (session.status, session.end_reason) == (SessionStatus.ABORTED, "refused")
    request = await staff.wait_for("request.created")
    assert request["payload"]["topic"] == "refused"
