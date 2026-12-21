import pytest
from sqlalchemy import select

from app.agent import agent
from app.config import settings
from app.db import SessionLocal
from app.hub import hub
from app.models import Observation, SessionStatus, TestSession, VisitPlan, VisitStatus

from .fakes import GOOD_WALK, FakeDevices, FakeSocket
from .test_ai_agent import use_ai

A_ID, B_TAG = 1, "RFID-B-0002"


async def plans(status: VisitStatus = VisitStatus.PENDING) -> list[VisitPlan]:
    async with SessionLocal() as db:
        return list(await db.scalars(select(VisitPlan).where(VisitPlan.status == status).order_by(VisitPlan.id)))


async def last_session() -> TestSession:
    async with SessionLocal() as db:
        session = await db.scalar(select(TestSession).order_by(TestSession.id.desc()))
    assert session is not None
    return session


async def listening(devices: FakeDevices, after: int = 0) -> None:
    """Temi가 묻기를 끝내고 Pi 마이크가 열릴 때까지."""
    await devices.pi.wait_for("listen.start", after=after)


def asked(devices: FakeDevices, words: str) -> list[str]:
    return [m["payload"]["text"] for m in devices.temi.of_type("temi.say") if words in m["payload"]["text"]]


async def arrive(devices: FakeDevices) -> None:
    await agent.judge_visits("twin")
    await listening(devices)


async def test_judgment_goes_to_the_resident_and_asks_who_they_are_before_anything(devices: FakeDevices) -> None:
    judged = await agent.judge_visits("twin")
    await listening(devices)

    assert judged["action"] == "visit_now" and judged["resident_name"] == "A"
    assert devices.temi.of_type("temi.goto")[0]["payload"] == {"location": "test_spot"}
    assert devices.pi.of_type("presence.check")
    assert asked(devices, "성함")
    pi = [m["type"] for m in devices.pi.sent]
    assert pi.index("listen.stop") < pi.index("listen.start")  # 묻는 동안 마이크를 닫고, 말을 끝낸 뒤 연다
    assert devices.pi.of_type("trial.start") == []
    assert agent.state is not None and agent.state.mode == "visit_identity"
    assert [p.status for p in await plans(VisitStatus.DONE)] == [VisitStatus.DONE]


async def test_name_then_yes_starts_the_walk_test(devices: FakeDevices) -> None:
    devices.walk = GOOD_WALK
    await arrive(devices)

    mark = devices.pi.mark()
    await devices.send("pi", "speech.heard", {"text": "네 제가 A예요"})
    await listening(devices, mark)
    await devices.send("pi", "speech.heard", {"text": "네 할게요"})
    await devices.temi.wait_for("temi.show", lambda m: m["payload"].get("screen") == "idle", timeout=10)

    assert asked(devices, "검사를 해볼까요")
    assert {m["payload"]["condition"] for m in devices.pi.of_type("trial.start")} == {"single", "animals", "countdown"}
    assert (await last_session()).status == SessionStatus.COMPLETED


async def test_later_schedules_a_revisit_after_the_interval_set_in_the_twin(devices: FakeDevices) -> None:
    await agent.set_visit_settings(revisit_minutes=7)
    await arrive(devices)

    mark = devices.pi.mark()
    await devices.send("pi", "rfid.scanned", {"tag": "RFID-A-0001"})
    await listening(devices, mark)
    await devices.send("pi", "speech.heard", {"text": "지금은 피곤해요 이따가 할게요"})
    said = await devices.temi.wait_for("temi.say", lambda m: "다시 올게요" in m["payload"]["text"])

    assert "7분" in said["payload"]["text"]
    (plan,) = await plans()
    assert 6.5 * 60 < (plan.due_at - (await last_session()).started_at).total_seconds() < 7.5 * 60
    assert (await last_session()).end_reason == "visit_later"
    assert agent.visit_plans[0]["id"] == plan.id


async def test_a_latin_name_said_aloud_is_taken_as_the_resident(devices: FakeDevices) -> None:
    await arrive(devices)

    await devices.send("pi", "speech.heard", {"text": "에이예요"})  # A님이 이름을 말하면 이렇게 받아 적힌다

    assert agent.state is not None and agent.state.mode == "visit_offer"


@pytest.mark.parametrize("answer", ["A", "에이", "에이예요", "A A A A", "에이, 에이."])
async def test_native_visit_confirms_a_without_ai_and_uses_pi_for_walking(
    devices: FakeDevices, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    monkeypatch.setattr(devices.temi, "virtual", False)
    ai = use_ai(monkeypatch, {"성함을 여쭈었고": {"action": "ask_again", "say": "다시 말씀해 주세요."}})
    await agent.demo_visit("RFID-A-0001")
    first = await devices.temi.wait_for("temi.ask")
    await devices.send("temi", "speech.heard", {"text": answer}, reply_to=first["id"])
    offer = await devices.temi.wait_for("temi.ask", lambda m: m["id"] != first["id"])

    assert ai.situations == []
    assert agent.state is not None and agent.state.mode == "visit_offer"
    assert devices.pi.of_type("listen.stop") and not devices.pi.of_type("listen.start")
    await devices.send("temi", "speech.heard", {"text": "네 할게요"}, reply_to=offer["id"])
    start = await devices.pi.wait_for("trial.start")
    assert start["payload"]["condition"] == "single"


async def test_native_visit_rejects_stale_or_negated_answers_and_keeps_pain_on_temi(
    devices: FakeDevices, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(devices.temi, "virtual", False)
    await agent.demo_visit("RFID-A-0001")
    first = await devices.temi.wait_for("temi.ask")
    await devices.send("pi", "speech.heard", {"text": "A"})
    await devices.send("temi", "speech.heard", {"text": "A"}, reply_to="old")
    await devices.send("temi", "speech.heard", {"text": "A가 아니에요"}, reply_to=first["id"])
    again = await devices.temi.wait_for("temi.ask", lambda m: m["id"] != first["id"])
    assert agent.state is not None and agent.state.mode == "visit_identity"
    mark = devices.temi.mark()
    await devices.send("pi", "rfid.scanned", {"tag": "RFID-A-0001"})
    offer = await devices.temi.wait_for("temi.ask", after=mark)
    await devices.send("temi", "speech.heard", {"text": "아파요"}, reply_to=again["id"])
    mark = devices.temi.mark()
    await devices.send("temi", "speech.heard", {"text": "무릎이 아파요"}, reply_to=offer["id"])
    await devices.temi.wait_for("temi.ask", after=mark)
    assert agent.snapshot()["mode"] == "pain_check"
    assert not devices.pi.of_type("listen.start")


async def test_someone_elses_card_is_not_taken_as_the_resident(devices: FakeDevices) -> None:
    await arrive(devices)

    await devices.send("pi", "rfid.scanned", {"tag": B_TAG})
    again = await devices.temi.wait_for("temi.say", lambda m: "B님 카드" in m["payload"]["text"])

    assert "A님 카드" in again["payload"]["text"]
    assert agent.state is not None and agent.state.mode == "visit_identity"
    assert devices.pi.of_type("trial.start") == []


async def test_nobody_in_view_schedules_a_revisit_without_talking(devices: FakeDevices) -> None:
    devices.presence = 0

    await agent.judge_visits("twin")
    await devices.temi.wait_for("temi.show", lambda m: m["payload"].get("screen") == "idle")

    assert asked(devices, "성함") == []
    assert (await last_session()).end_reason == "visit_absent"
    assert len(await plans()) == 1


async def test_no_reply_asks_up_to_three_times_then_schedules_a_revisit(devices: FakeDevices,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "visit_reply_s", 0.05)  # 대답을 기다리는 시간 자체가 시험 대상이다

    await agent.judge_visits("twin")
    await devices.temi.wait_for("temi.show", lambda m: m["payload"].get("screen") == "idle")

    assert len(asked(devices, "성함")) == 3
    assert (await last_session()).end_reason == "visit_no_reply"
    assert len(await plans()) == 1


async def test_speech_while_temi_is_still_asking_is_not_taken_as_an_answer(devices: FakeDevices) -> None:
    await arrive(devices)
    hub.devices["temi"] = FakeSocket()  # 다음 질문은 테스트가 say_done을 보낼 때까지 말하는 중이다
    temi = hub.devices["temi"]

    await devices.send("pi", "speech.heard", {"text": "음"})  # 알아들을 수 없어 다시 묻는다
    question = await temi.wait_for("temi.say")  # type: ignore[attr-defined]
    await devices.send("pi", "speech.heard", {"text": "저는 테니예요 제가 A예요"})  # Temi 자기 목소리 조각

    assert agent.state is not None and agent.state.mode == "visit_identity"
    assert agent.state.visit_speaking

    mark = devices.pi.mark()
    await devices.send("temi", "temi.say_done", reply_to=question["id"])
    await listening(devices, mark)
    await devices.send("pi", "speech.heard", {"text": "네 제가 A예요"})

    assert agent.state is not None and agent.state.mode == "visit_offer"


async def test_answers_it_cannot_understand_end_the_visit_after_three_asks(devices: FakeDevices) -> None:
    await arrive(devices)

    for _ in range(3):
        mark = devices.pi.mark()
        await devices.send("pi", "speech.heard", {"text": "음"})
        if agent.state is None:
            break
        await listening(devices, mark)

    assert len(asked(devices, "성함")) == 3
    assert (await last_session()).end_reason == "visit_unclear"
    assert asked(devices, "잘 알아듣지 못했어요")
    assert len(await plans()) == 1


async def test_a_due_revisit_is_carried_out_by_the_planner(devices: FakeDevices) -> None:
    await agent.set_visit_settings(revisit_minutes=1)
    await agent._schedule_revisit(A_ID, "테스트")
    async with SessionLocal() as db:
        (plan,) = list(await db.scalars(select(VisitPlan)))
        plan.due_at = plan.due_at.replace(year=2000)
        await db.commit()

    await agent.check_visits()
    await listening(devices)

    assert await plans() == []
    assert agent.last_visit_judgment is not None and agent.last_visit_judgment["trigger"] == "plan"
    assert agent.state is not None and agent.state.mode == "visit_identity"


async def test_guardrails_keep_the_agent_from_visiting(devices: FakeDevices, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "visit_hours", "0-0")
    judged = await agent.judge_visits("twin")
    assert judged["action"] == "wait" and "방문 시간" in judged["reason"]

    monkeypatch.setattr(settings, "visit_hours", "0-24")
    monkeypatch.setattr(settings, "visit_max_per_day", 0)
    judged = await agent.judge_visits("twin")
    assert judged["action"] == "wait" and "번 찾아갔다" in judged["reason"]

    assert devices.temi.of_type("temi.goto") == []


async def test_a_visit_is_not_started_while_a_walk_test_runs(devices: FakeDevices) -> None:
    await devices.send("pi", "rfid.scanned", {"tag": B_TAG})
    await devices.pi.wait_for("trial.start")

    judged = await agent.judge_visits("twin")

    assert judged["action"] == "wait" and "다른 검사" in judged["reason"]
    assert agent.state is not None and agent.state.resident_name == "B"


async def test_visit_settings_survive_a_restart(fresh_state: None) -> None:
    await agent.set_visit_settings(revisit_minutes=12, auto_visit=False)
    agent.visit_settings = {}

    await agent.load_visits()

    assert agent.visit_settings["revisit_minutes"] == 12 and agent.visit_settings["auto_visit"] is False
    with pytest.raises(ValueError):
        await agent.set_visit_settings(revisit_minutes=0)


async def test_temi_never_says_its_own_name(devices: FakeDevices) -> None:
    await agent._temi("temi.say", {"text": "저는 Temi예요. 테미가 도와드릴게요"})

    said = await devices.temi.wait_for("temi.say")
    assert said["payload"]["text"] == "저는 도우미예요. 도우미가 도와드릴게요"


async def test_the_visit_reason_is_left_for_staff_and_guardian(devices: FakeDevices) -> None:
    await arrive(devices)

    async with SessionLocal() as db:
        notes = list(await db.scalars(select(Observation.text).where(Observation.resident_id == A_ID)))
    assert any(n.startswith("A님을 찾아가요. 이유:") for n in notes)
