"""Temi 화면의 게임 버튼(game.request). 누구 게임인지는 화면에서 고른 어르신(tag)이나 바로 전에 찍은 카드로 정한다."""

import time

from sqlalchemy import select

from app.agent import agent
from app.config import settings
from app.db import SessionLocal
from app.models import AgentRequest, GameResult, GameStatus, Resident, SessionStatus, Trial, TrialStatus

from .fakes import FakeDevices
from .test_care_flow import current_session, start_first_walk

WHACK_RESULT = {"rt_ms": [410, 380, 520, 450], "correct": [True, True, False, True]}


async def games(session_id: int) -> list[GameResult]:
    """그 검사의 게임(시드에는 시연용 게임 기록이 따로 있다)."""
    async with SessionLocal() as db:
        query = select(GameResult).where(GameResult.session_id == session_id)
        return list(await db.scalars(query.order_by(GameResult.id)))


async def test_without_a_card_temi_asks_for_one_and_nothing_starts(devices: FakeDevices) -> None:
    await devices.send("temi", "game.request", {"game_type": "whack"})

    said = devices.temi.of_type("temi.say")
    assert said and "카드" in said[-1]["payload"]["text"]
    assert devices.pi.of_type("game.start") == []
    assert agent.state is None
    assert devices.temi.of_type("temi.show") == []


async def test_button_right_after_the_card_switches_the_walk_to_whack(devices: FakeDevices) -> None:
    await start_first_walk(devices)  # 카드를 찍자 걷기 검사가 시작됐다
    walking = await current_session()

    await devices.send("temi", "game.request", {"game_type": "whack", "level": 2})

    start = await devices.pi.wait_for("game.start")
    assert start["payload"]["game_type"] == "whack" and start["payload"]["level"] == 2
    assert devices.pi.of_type("trial.abort")[-1]["payload"]["reason"] == "switched_to_game"
    shown = await devices.temi.wait_for("temi.show", lambda m: m["payload"].get("screen") == "game")
    assert shown["payload"]["game_id"] == start["payload"]["game_id"]
    async with SessionLocal() as db:
        trial = await db.scalar(select(Trial).where(Trial.session_id == walking.id))
    assert trial is not None and trial.status == TrialStatus.ABORTED

    await devices.send("pi", "game.completed", {"game_id": start["payload"]["game_id"], **WHACK_RESULT})
    await devices.temi.wait_for("temi.show", lambda m: m["payload"].get("screen") == "idle")

    session = await current_session()
    assert session.id == walking.id and session.status == SessionStatus.COMPLETED
    [game] = await games(walking.id)
    assert (game.session_id, game.status, game.accuracy) == (walking.id, GameStatus.COMPLETED, 0.75)


async def test_after_the_walk_ended_a_recent_card_opens_a_game_session(devices: FakeDevices) -> None:
    await start_first_walk(devices)
    first = await current_session()
    await agent.abort_session("test_walk_done")  # 걷기 검사가 끝난 뒤

    await devices.send("temi", "game.request", {})

    start = await devices.pi.wait_for("game.start")
    assert start["payload"]["game_type"] == "whack"  # 기본은 두더지
    session = await current_session()
    assert session.id != first.id and session.resident_id == first.resident_id
    assert any("두더지" in m["payload"]["text"] for m in devices.temi.of_type("temi.say"))
    async with SessionLocal() as db:
        assert await db.scalar(select(Trial).where(Trial.session_id == session.id)) is None

    await devices.send("pi", "game.completed", {"game_id": start["payload"]["game_id"], **WHACK_RESULT})
    await devices.temi.wait_for("temi.show", lambda m: m["payload"].get("screen") == "idle")
    assert (await current_session()).status == SessionStatus.COMPLETED


async def test_a_resident_picked_on_the_temi_screen_opens_a_game_session_without_a_card(devices: FakeDevices) -> None:
    await devices.send("temi", "game.request", {"game_type": "stroop", "tag": "RFID-B-0002"})

    show = await devices.temi.wait_for("temi.show", lambda m: m["payload"].get("screen") == "game")
    assert show["payload"]["game_type"] == "stroop" and show["payload"]["game_id"] > 0
    session = await current_session()
    async with SessionLocal() as db:
        picked = await db.scalar(select(Resident).where(Resident.rfid_tag == "RFID-B-0002"))
    assert picked is not None and session.resident_id == picked.id
    assert devices.pi.of_type("game.start") == []  # 스트룹은 Temi 화면에서 한다


async def test_an_unknown_picked_card_starts_nothing(devices: FakeDevices) -> None:
    await devices.send("temi", "game.request", {"game_type": "whack", "tag": "RFID-X-9999"})

    assert "등록되지 않은" in devices.temi.of_type("temi.say")[-1]["payload"]["text"]
    assert agent.state is None and devices.pi.of_type("game.start") == []


async def test_an_old_card_is_not_enough(devices: FakeDevices) -> None:
    await start_first_walk(devices)
    await agent.abort_session("test_walk_done")
    assert agent.last_card is not None
    agent.last_card = (agent.last_card[0], time.monotonic() - settings.game_card_window_s - 1)

    await devices.send("temi", "game.request", {"game_type": "whack"})

    assert "카드" in devices.temi.of_type("temi.say")[-1]["payload"]["text"]
    assert devices.pi.of_type("game.start") == []


async def test_a_second_press_during_the_game_is_ignored(devices: FakeDevices) -> None:
    await start_first_walk(devices)
    await devices.send("temi", "game.request", {"game_type": "whack"})
    await devices.pi.wait_for("game.start")

    await devices.send("temi", "game.request", {"game_type": "whack"})

    assert len(devices.pi.of_type("game.start")) == 1
    assert len(await games((await current_session()).id)) == 1


async def test_bad_level_is_refused(devices: FakeDevices) -> None:
    await devices.send("temi", "game.request", {"game_type": "whack", "level": 9})
    assert devices.temi.of_type("error")


async def test_a_failed_button_pad_ends_the_game_and_asks_staff_to_check(devices: FakeDevices) -> None:
    await start_first_walk(devices)
    walking = await current_session()
    await devices.send("temi", "game.request", {"game_type": "whack"})
    start = await devices.pi.wait_for("game.start")

    await devices.send("pi", "game.failed", {"game_id": start["payload"]["game_id"], "reason": "no answer from the pad"})
    await devices.temi.wait_for("temi.show", lambda m: m["payload"].get("screen") == "idle")

    session = await current_session()
    assert session.id == walking.id and session.status == SessionStatus.ABORTED
    [game] = await games(walking.id)
    assert game.status == GameStatus.ABORTED
    async with SessionLocal() as db:
        request = await db.scalar(select(AgentRequest).where(AgentRequest.session_id == walking.id,
                                                             AgentRequest.topic == "game_failed"))
    assert request is not None


async def test_game_failed_without_a_running_game_is_ignored(devices: FakeDevices) -> None:
    await devices.send("pi", "game.failed", {"game_id": 999, "reason": "no answer from the pad"})

    assert agent.state is None
    assert devices.temi.of_type("temi.say") == []
