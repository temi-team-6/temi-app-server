import asyncio

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.agent import agent
from app.config import settings
from app.db import SessionLocal
from app.hub import hub
from app.models import AgentRequest, Resident, TestSession, Trial, TrialStatus, VisitPlan
from app.twin.control import Twin, TwinError
from app.twin.devices import GAME_RESULT
from app.twin.monitor import monitor
from app.twin.scenarios import SCENARIOS

from .conftest import login
from .fakes import FakeDevices, FakeSocket
from .test_ai_agent import use_ai


async def run(twin: Twin, scenario_id: str) -> None:
    task = await twin.run(scenario_id)
    await asyncio.wait_for(task, timeout=10)
    assert twin.last_error is None, twin.last_error


@pytest.mark.parametrize("scenario_id", [s.id for s in SCENARIOS.values() if s.drives])
async def test_device_scenarios_run_to_the_end_as_virtual_records(fresh_state: None, scenario_id: str) -> None:
    twin = Twin(pace=0)

    await run(twin, scenario_id)

    assert agent.state is None
    async with SessionLocal() as db:
        session = await db.scalar(select(TestSession).order_by(TestSession.id.desc()))
    assert session is not None and session.synthetic and session.ended_at is not None
    assert monitor.world["person"] is None and monitor.world["temi"]["screen"] == "idle"


async def test_guardian_answer_scenarios_follow_the_signal(fresh_state: None) -> None:
    twin = Twin(pace=0)
    await run(twin, "slow_both")
    async with SessionLocal() as db:
        question = await db.scalar(select(AgentRequest).where(AgentRequest.session_id.is_not(None)))
    assert question is not None and question.explanation

    await run(twin, "guardian_decline")

    async with SessionLocal() as db:
        consult = await db.scalar(select(AgentRequest).where(AgentRequest.topic == "consult"))
    assert consult is not None


async def test_scenarios_drive_only_the_virtual_pi_with_a_real_temi(fresh_state: None) -> None:
    real_temi = FakeDevices(attach=("temi",))
    real_temi.temi.virtual = False  # type: ignore[misc]
    real_temi.game_result = GAME_RESULT  # 실제 Temi에서 사람이 스트룹을 푼다
    twin = Twin(pace=0)

    await run(twin, "pain_mild")
    await run(twin, "refuse")

    assert hub.devices["temi"] is real_temi.temi
    heard = [e["peer"] for e in monitor.log if e["dir"] == "in" and e["type"] == "speech.heard"]
    assert heard and set(heard) == {"pi"}
    assert real_temi.temi.of_type("temi.ask")  # 통증을 묻는 말은 실제 Temi가 했다
    await real_temi.drain()


async def test_fall_button_alerts_and_calls_through_a_real_temi(fresh_state: None) -> None:
    real_temi = FakeDevices(attach=("temi",))
    real_temi.temi.virtual = False  # type: ignore[misc]
    twin = Twin(pace=0)
    await twin.set_device("pi", True)
    assert twin.devices is not None

    await twin.rfid("RFID-B-0002")
    go = await twin.devices.pi.wait_for("trial.go")
    await twin.fall()

    await real_temi.temi.wait_for("temi.video_call")
    abort = await twin.devices.pi.wait_for("trial.abort")
    assert abort["payload"] == {"trial_id": go["payload"]["trial_id"], "reason": "safety:fall"}
    async with SessionLocal() as db:
        alert = await db.scalar(select(AgentRequest).where(AgentRequest.topic == "emergency"))
    assert alert is not None
    await twin.stop()
    await real_temi.drain()


async def test_manual_walk_drives_the_current_trial_with_a_real_temi(fresh_state: None) -> None:
    real_temi = FakeDevices(attach=("temi",))
    real_temi.temi.virtual = False  # type: ignore[misc]
    twin = Twin(pace=0)
    await run(twin, "normal")  # 이 시나리오의 걷기 결과가 남아 있어도 직접 조작에서는 쓰지 않아야 한다
    assert twin.devices is not None
    pi = twin.devices.pi

    with pytest.raises(TwinError, match="출발 신호"):
        await twin.walk("good")
    mark = pi.mark()
    await twin.rfid("RFID-A-0001")
    first = await pi.wait_for("trial.go", after=mark)
    await twin.walk("stopped")
    with pytest.raises(TwinError, match="이미 걷는 중"):
        await twin.walk("good")
    retry = await pi.wait_for("trial.start", lambda m: m["payload"]["attempt"] == 2, after=mark)
    retry_id = retry["payload"]["trial_id"]
    await pi.wait_for("trial.go", lambda m: m["payload"]["trial_id"] == retry_id, after=mark)
    await twin.walk("good")
    await pi.wait_for("trial.start", lambda m: m["payload"]["condition"] == "animals", after=mark)

    async with SessionLocal() as db:
        stopped = await db.get(Trial, first["payload"]["trial_id"])
        valid = await db.get(Trial, retry_id)
    assert stopped is not None and stopped.invalid_reason == "stopped"
    assert valid is not None and valid.status == TrialStatus.VALID
    assert hub.devices["temi"] is real_temi.temi
    await twin.stop()
    await real_temi.drain()


async def test_monitor_tracks_walk_position_and_broadcasts(devices: FakeDevices) -> None:
    watcher = FakeSocket()
    monitor.clients.add(watcher)  # type: ignore[arg-type]
    await devices.send("pi", "rfid.scanned", {"tag": "RFID-A-0001"})
    go = await devices.pi.wait_for("trial.go")

    await devices.send("pi", "trial.progress", {"trial_id": go["payload"]["trial_id"], "position_m": 1.5})

    assert monitor.world["person"]["phase"] == "walking"
    assert monitor.world["person"]["position_m"] == 1.5
    last = watcher.sent[-1]
    assert last["kind"] == "state" and last["agent"]["condition"] == "single"
    assert any(m.get("entry", {}).get("type") == "trial.progress" for m in watcher.sent)
    monitor.clients.discard(watcher)  # type: ignore[arg-type]


async def test_twin_api_is_staff_only_and_off_by_default(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    staff = await login(client, "staff1")
    assert (await client.get("/api/twin/status", headers=staff)).status_code == 403

    monkeypatch.setattr(settings, "twin_enabled", True)
    guardian = await client.get("/api/twin/status", headers=await login(client, "guardian_a"))
    status = await client.get("/api/twin/status", headers=staff)

    assert guardian.status_code == 403
    assert status.status_code == 200
    assert {s["id"] for s in status.json()["scenarios"]} == set(SCENARIOS)


async def test_twin_api_sends_temi_to_a_saved_location(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "twin_enabled", True)
    staff = await login(client, "staff1")
    offline = await client.post("/api/twin/temi/goto", json={"location": "Test_spot"}, headers=staff)
    temi = FakeDevices(pace=0, attach=("temi",))

    res = await client.post("/api/twin/temi/goto", json={"location": "Test_spot"}, headers=staff)
    await temi.drain()

    assert offline.status_code == 409
    assert res.status_code == 200
    assert temi.temi.of_type("temi.goto")[-1]["payload"] == {"location": "Test_spot"}
    assert monitor.world["temi"]["location"] == "Test_spot"


async def test_twin_api_will_not_replace_a_real_device(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "twin_enabled", True)
    hub.devices["temi"] = FakeSocket()
    hub.devices["temi"].virtual = False  # type: ignore[attr-defined]

    res = await client.post("/api/twin/devices/temi", json={"virtual": True}, headers=await login(client, "staff1"))

    assert res.status_code == 409
    assert "실제 temi" in res.json()["detail"]


async def test_temi_game_button_after_a_card_runs_whack_on_the_virtual_pi(fresh_state: None) -> None:
    twin = Twin(pace=0)
    await twin.set_device("pi", True)
    await twin.set_device("temi", True)
    assert twin.devices is not None
    pi = twin.devices.pi

    await twin.rfid("RFID-A-0001")
    await pi.wait_for("trial.go")
    await twin.request_game("whack")
    start = await pi.wait_for("game.start")
    assert monitor.world["game"] is not None and monitor.world["game"]["game_type"] == "whack"

    await twin.finish_game()
    await twin.devices.temi.wait_for("temi.show", lambda m: m["payload"].get("screen") == "idle")
    assert start["payload"]["game_type"] == "whack" and agent.state is None
    await twin.stop()


async def test_twin_api_judges_visits_and_changes_the_revisit_interval(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "twin_enabled", True)
    staff = await login(client, "staff1")

    saved = await client.put("/api/twin/visits/settings", json={"revisit_minutes": 5}, headers=staff)
    rejected = await client.put("/api/twin/visits/settings", json={"revisit_minutes": 0}, headers=staff)
    judged = await client.post("/api/twin/visits/judge", headers=staff)
    missing = await client.delete("/api/twin/visits/999", headers=staff)
    guardian = await client.post("/api/twin/visits/judge", headers=await login(client, "guardian_a"))

    assert saved.status_code == 200 and agent.visit_settings["revisit_minutes"] == 5
    assert rejected.status_code == 409
    assert judged.status_code == 200 and agent.last_visit_judgment is not None
    assert agent.last_visit_judgment["action"] == "wait" and "Temi" in agent.last_visit_judgment["reason"]
    assert missing.status_code == 409
    assert guardian.status_code == 403


async def test_demo_visit_starts_once_even_at_daily_limit_and_waits_for_a_real_reply(
    client: AsyncClient, devices: FakeDevices, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "twin_enabled", True)
    monkeypatch.setattr(settings, "visit_max_per_day", 0)
    staff = await login(client, "staff1")

    responses = await asyncio.gather(*(client.post("/api/twin/visits/now", headers=staff) for _ in range(2)))

    assert sorted(r.status_code for r in responses) == [200, 409]
    await devices.pi.wait_for("listen.start")
    assert [m["payload"]["location"] for m in devices.temi.of_type("temi.goto")] == ["test_spot"]
    assert agent.state is not None and agent.state.mode == "visit_identity"
    assert agent.last_visit_judgment is not None and agent.last_visit_judgment["trigger"] == "demo"
    assert devices.pi.of_type("trial.start") == []
    async with SessionLocal() as db:
        assert await db.scalar(select(VisitPlan)) is None


async def test_demo_visit_does_not_schedule_an_unattended_return(
    client: AsyncClient, devices: FakeDevices, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "twin_enabled", True)
    ai = use_ai(monkeypatch, {"": {"action": "wait", "say": ""}})
    devices.presence = 0

    response = await client.post("/api/twin/visits/now", headers=await login(client, "staff1"))

    assert response.status_code == 200
    await devices.temi.wait_for("temi.show", lambda m: m["payload"]["screen"] == "idle")
    assert ai.situations == []
    async with SessionLocal() as db:
        assert await db.scalar(select(VisitPlan)) is None


async def test_demo_visit_rejects_offline_or_missing_destination_without_queuing(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "twin_enabled", True)
    staff = await login(client, "staff1")
    path = "/api/twin/visits/now"
    assert (await client.post(path, headers=await login(client, "guardian_a"))).status_code == 403
    assert (await client.post(path, headers=staff)).status_code == 409
    devices = FakeDevices()
    async with SessionLocal() as db:
        resident = await db.scalar(select(Resident).where(Resident.name == "A"))
        assert resident is not None
        resident.visit_location = None
        await db.commit()

    assert (await client.post(path, headers=staff)).status_code == 409
    assert agent.state is None and not devices.temi.of_type("temi.goto")
    async with SessionLocal() as db:
        assert await db.scalar(select(VisitPlan)) is None
