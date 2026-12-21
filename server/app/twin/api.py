from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from ..auth import current_user
from ..config import settings
from ..models import GameType, Role, User
from .control import TwinError, twin
from .devices import WalkKind


def staff_with_twin(user: User = Depends(current_user)) -> User:
    if user.role != Role.STAFF:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "staff only")
    if not settings.twin_enabled:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "twin disabled (TWIN_ENABLED=false)")
    return user


router = APIRouter(prefix="/api/twin", tags=["twin"], dependencies=[Depends(staff_with_twin)],
                   generate_unique_id_function=lambda route: f"twin_{route.name}")


class DeviceIn(BaseModel):
    virtual: bool


class SpeechIn(BaseModel):
    text: str
    reply_to: str | None = None


class RfidIn(BaseModel):
    tag: str


class CallIn(BaseModel):
    answered: bool


class GameIn(BaseModel):
    game_type: GameType = GameType.WHACK


class WalkIn(BaseModel):
    result: WalkKind


class GotoIn(BaseModel):
    location: str = Field(min_length=1)


class VisitSettingsIn(BaseModel):
    revisit_minutes: float | None = None
    auto_visit: bool | None = None


async def _guard(action: Any) -> dict[str, Any]:
    try:
        await action
    except TwinError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
    return twin.status()


@router.get("/status")
async def status_() -> dict[str, Any]:
    return twin.status()


@router.post("/devices/{device}")
async def set_device(device: str, body: DeviceIn) -> dict[str, Any]:
    return await _guard(twin.set_device(device, body.virtual))


@router.post("/scenarios/{scenario_id}")
async def run_scenario(scenario_id: str) -> dict[str, Any]:
    return await _guard(twin.run(scenario_id))


@router.post("/stop")
async def stop() -> dict[str, Any]:
    return await _guard(twin.stop())


@router.post("/temi/speech")
async def speech(body: SpeechIn) -> dict[str, Any]:
    return await _guard(twin.speak(body.text, body.reply_to))


@router.post("/temi/call")
async def call(body: CallIn) -> dict[str, Any]:
    return await _guard(twin.answer_call(body.answered))


@router.post("/temi/goto")
async def goto(body: GotoIn) -> dict[str, Any]:
    return await _guard(twin.goto(body.location))


@router.post("/visits/judge")
async def judge_visit() -> dict[str, Any]:
    return await _guard(twin.judge_visit())


@router.post("/visits/now")
async def visit_now() -> dict[str, Any]:
    return await _guard(twin.visit_now())


@router.put("/visits/settings")
async def visit_settings(body: VisitSettingsIn) -> dict[str, Any]:
    return await _guard(twin.set_visit_settings(body.revisit_minutes, body.auto_visit))


@router.delete("/visits/{plan_id}")
async def cancel_visit(plan_id: int) -> dict[str, Any]:
    return await _guard(twin.cancel_visit(plan_id))


@router.post("/pi/rfid")
async def rfid(body: RfidIn) -> dict[str, Any]:
    return await _guard(twin.rfid(body.tag))


@router.post("/pi/walk")
async def walk(body: WalkIn) -> dict[str, Any]:
    return await _guard(twin.walk(body.result))


@router.post("/pi/fall")
async def fall() -> dict[str, Any]:
    return await _guard(twin.fall())


@router.post("/temi/game")
async def request_game(body: GameIn) -> dict[str, Any]:
    return await _guard(twin.request_game(body.game_type.value))


@router.post("/pi/game")
async def game() -> dict[str, Any]:
    return await _guard(twin.finish_game())
