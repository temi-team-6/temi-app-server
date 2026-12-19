from httpx import AsyncClient
from sqlalchemy import select

from app.agent.walk import MOVE_FAILED_SAY
from app.db import SessionLocal
from app.models import AgentRequest, Observation, ObservationSource, Role, SessionStatus, TestSession
from app.twin.monitor import monitor

from .conftest import get_user, login
from .fakes import GOOD_WALK, SLOW_DUAL_WALK, FakeDevices, Message, connect_app

SLOW_ANIMALS: Message = {**GOOD_WALK["animals"], "speed_mps": 0.88}


def is_idle(msg: dict) -> bool:
    return msg["payload"].get("screen") == "idle"


async def test_normal_walk_completes_without_guardian_question(devices: FakeDevices) -> None:
    guardian_b = connect_app(await get_user("guardian_b"))
    devices.walk = GOOD_WALK

    await devices.send("pi", "rfid.scanned", {"tag": "RFID-B-0002"})
    await devices.temi.wait_for("temi.show", is_idle)

    conditions = [m["payload"]["condition"] for m in devices.pi.of_type("trial.start")]
    assert conditions == ["single", "animals", "countdown"]
    assert len(devices.pi.of_type("trial.go")) == 3
    assert guardian_b.of_type("request.created") == []
    async with SessionLocal() as db:
        session = await db.scalar(select(TestSession).order_by(TestSession.id.desc()))
    assert session is not None and session.status == SessionStatus.COMPLETED
    ended = await guardian_b.wait_for("session.ended")
    assert ended["payload"]["session_id"] == session.id and ended["payload"]["status"] == "completed"


async def test_first_walk_starts_only_after_temi_reaches_the_course(devices: FakeDevices) -> None:
    devices.walk = GOOD_WALK

    await devices.send("pi", "rfid.scanned", {"tag": "RFID-B-0002"})
    await devices.pi.wait_for("trial.start")

    goto = devices.temi.of_type("temi.goto")
    assert [m["payload"] for m in goto] == [{"location": "보행_측정"}]
    order = [e["type"] for e in monitor.log if e["type"] in ("temi.goto", "temi.arrived", "trial.start")]
    assert order[:3] == ["temi.goto", "temi.arrived", "trial.start"]
    await devices.temi.wait_for("temi.show", is_idle)


async def test_session_ends_and_tells_staff_when_temi_cannot_reach_the_course(fresh_state: None) -> None:
    devices = FakeDevices(pace=100)  # 가상 Temi가 스스로 도착하기 전에 실패를 보낸다
    staff = connect_app(await get_user("staff1"))

    await devices.send("pi", "rfid.scanned", {"tag": "RFID-A-0001"})
    await devices.temi.wait_for("temi.goto")
    await devices.send("temi", "temi.goto_failed", {"location": "보행_측정", "reason": "obstacle"})
    created = await staff.wait_for("request.created")
    await devices.temi.wait_for("temi.show", is_idle)

    assert devices.pi.of_type("trial.start") == []
    assert created["payload"]["topic"] == "move_failed" and created["payload"]["target_role"] == Role.STAFF
    assert MOVE_FAILED_SAY in [m["payload"]["text"] for m in devices.temi.of_type("temi.say")]
    async with SessionLocal() as db:
        session = await db.scalar(select(TestSession).order_by(TestSession.id.desc()))
    assert session is not None and session.status == SessionStatus.ABORTED
    assert session.end_reason == "move_failed: obstacle"
    devices.cancel()


async def test_invalid_trial_is_retried(devices: FakeDevices) -> None:
    devices.walk = {**GOOD_WALK, "single": {**GOOD_WALK["single"], "stopped": True}}

    await devices.send("pi", "rfid.scanned", {"tag": "RFID-A-0001"})
    await devices.temi.wait_for("temi.show", is_idle)

    attempts = [m["payload"]["attempt"] for m in devices.pi.of_type("trial.start")
                if m["payload"]["condition"] == "single"]
    assert attempts == [1, 2, 3]


async def test_slow_dual_task_asks_only_that_guardian(devices: FakeDevices, client: AsyncClient) -> None:
    guardian_a = connect_app(await get_user("guardian_a"))
    guardian_b = connect_app(await get_user("guardian_b"))
    staff = connect_app(await get_user("staff1"))
    devices.walk = SLOW_DUAL_WALK

    await devices.send("pi", "rfid.scanned", {"tag": "RFID-B-0002"})
    created = await guardian_b.wait_for("request.created")
    await devices.temi.wait_for("temi.show", is_idle)

    assert created["payload"]["topic"] == "condition_check"
    assert "두 가지 과제" in created["payload"]["explanation"]
    assert len(devices.pi.of_type("trial.start")) == 3
    assert guardian_a.of_type("request.created") == []
    assert staff.of_type("request.created") == []

    headers = await login(client, "guardian_b")
    res = await client.post(f"/api/requests/{created['payload']['id']}/answer",
                            json={"answer": "평소와 같아요"}, headers=headers)
    assert res.status_code == 200, res.text

    updated = await guardian_b.wait_for("request.updated")
    assert updated["payload"]["status"] == "answered"
    assert guardian_a.of_type("request.updated") == []


async def last_agent_observation() -> str:
    async with SessionLocal() as db:
        obs = await db.scalar(select(Observation).where(Observation.source == ObservationSource.AGENT)
                              .order_by(Observation.id.desc()))
    assert obs is not None
    return obs.text


async def test_single_task_signal_is_retested_and_not_sent_when_inconsistent(devices: FakeDevices) -> None:
    guardian_b = connect_app(await get_user("guardian_b"))
    devices.walk = {**GOOD_WALK, "animals": [SLOW_ANIMALS, SLOW_ANIMALS]}

    await devices.send("pi", "rfid.scanned", {"tag": "RFID-B-0002"})
    await devices.temi.wait_for("temi.show", is_idle)

    starts = [(m["payload"]["condition"], m["payload"]["attempt"]) for m in devices.pi.of_type("trial.start")]
    assert starts == [("single", 1), ("animals", 1), ("countdown", 1), ("animals", 2)]
    assert guardian_b.of_type("request.created") == []
    assert "한 과제에서만" in await last_agent_observation()


async def test_single_task_signal_that_recovers_on_retest_is_temporary(devices: FakeDevices) -> None:
    guardian_b = connect_app(await get_user("guardian_b"))
    devices.walk = {**GOOD_WALK, "animals": [SLOW_ANIMALS, GOOD_WALK["animals"]]}

    await devices.send("pi", "rfid.scanned", {"tag": "RFID-B-0002"})
    await devices.temi.wait_for("temi.show", is_idle)

    assert len(devices.pi.of_type("trial.start")) == 4
    assert guardian_b.of_type("request.created") == []
    assert "일시적" in await last_agent_observation()


async def test_guardian_decline_answer_asks_staff_for_consult(devices: FakeDevices, client: AsyncClient) -> None:
    staff = connect_app(await get_user("staff1"))
    devices.walk = SLOW_DUAL_WALK
    await devices.send("pi", "rfid.scanned", {"tag": "RFID-B-0002"})
    await devices.temi.wait_for("temi.show", is_idle)
    async with SessionLocal() as db:
        question = await db.scalar(select(AgentRequest).where(AgentRequest.session_id.is_not(None)))
    assert question is not None

    headers = await login(client, "guardian_b")
    res = await client.post(f"/api/requests/{question.id}/answer",
                            json={"answer": "요즘 길을 자주 헤매세요"}, headers=headers)
    assert res.status_code == 200, res.text

    consult = await staff.wait_for("request.created", lambda m: m["payload"]["topic"] == "consult")
    assert consult["payload"]["kind"] == "check"


async def test_session_start_is_announced_to_staff_only(devices: FakeDevices) -> None:
    staff = connect_app(await get_user("staff1"))
    guardian_b = connect_app(await get_user("guardian_b"))
    devices.walk = GOOD_WALK

    await devices.send("pi", "rfid.scanned", {"tag": "RFID-B-0002"})
    started = await staff.wait_for("session.started")
    await devices.temi.wait_for("temi.show", is_idle)

    async with SessionLocal() as db:
        session = await db.scalar(select(TestSession).order_by(TestSession.id.desc()))
    assert session is not None and started["payload"] == {"resident_id": session.resident_id, "session_id": session.id}
    assert guardian_b.of_type("session.started") == []
