import asyncio
import logging
from typing import Any

from ..agent import agent
from ..hub import hub
from ..protocol import make
from .devices import GAME_RESULT, GOOD_WALK, TEMI_GAMES, WALK_CHANGES, VirtualDevices, WalkKind
from .monitor import monitor
from .scenarios import RFID, SCENARIOS, Ctx

log = logging.getLogger(__name__)

DEVICES = ("temi", "pi")


class TwinError(Exception):
    pass


class Twin:
    """트윈의 가상 기기와 시나리오 실행을 관리한다. 시나리오는 한 번에 하나만 돈다."""

    def __init__(self, pace: float = 1.0) -> None:
        self.pace = pace
        self.devices: VirtualDevices | None = None
        self.task: asyncio.Task[None] | None = None
        self.running: str | None = None
        self.last_error: str | None = None

    def _devices(self) -> VirtualDevices:
        if self.devices is None:
            self.devices = VirtualDevices(pace=self.pace, attach=())
        return self.devices

    def status(self) -> dict[str, Any]:
        return {
            "devices": hub.device_modes(),
            "running": self.running,
            "last_error": self.last_error,
            "scenarios": [{"id": s.id, "title": s.title, "description": s.description, "drives": sorted(s.drives)}
                          for s in SCENARIOS.values()],
        }

    async def set_device(self, device: str, on: bool) -> None:
        if device not in DEVICES:
            raise TwinError(f"모르는 기기: {device}")
        devices = self._devices()
        if on:
            if device in hub.devices and not devices.attached(device):
                raise TwinError(f"실제 {device}가 연결돼 있어 가상 {device}를 붙일 수 없습니다.")
            devices.attach(device)
        else:
            devices.detach(device)
        await monitor.broadcast()

    async def run(self, scenario_id: str) -> asyncio.Task[None]:
        scenario = SCENARIOS.get(scenario_id)
        if scenario is None:
            raise TwinError(f"모르는 시나리오: {scenario_id}")
        if self.running is not None:
            raise TwinError(f"'{SCENARIOS[self.running].title}' 시나리오가 진행 중입니다.")
        if scenario.drives and agent.state is not None:
            raise TwinError("진행 중인 검사가 있습니다. 먼저 중지하세요.")
        devices = self._devices()
        for device in DEVICES:
            if device in hub.devices and not devices.attached(device):
                if device in scenario.drives:
                    raise TwinError(f"이 시나리오는 가상 {device}가 필요한데, 실제 {device}가 연결돼 있습니다.")
                continue
            devices.attach(device)
        devices.walk, devices.call_answers, devices.game_result, devices.presence = None, [], None, 1
        self.running, self.last_error = scenario_id, None
        self.task = asyncio.create_task(self._run(scenario_id, Ctx(devices)))
        await monitor.broadcast()
        return self.task

    async def _run(self, scenario_id: str, ctx: Ctx) -> None:
        try:
            await SCENARIOS[scenario_id].run(ctx)
        except asyncio.CancelledError:
            self.last_error = "중지됨"
            raise
        except (LookupError, TimeoutError) as e:
            self.last_error = str(e) or "시간 안에 다음 단계가 오지 않았습니다."
            log.warning("twin scenario %s failed: %s", scenario_id, self.last_error)
        finally:
            self.running = None
            await monitor.broadcast()

    async def stop(self) -> None:
        if self.task is not None and not self.task.done():
            self.task.cancel()
        if self.devices is not None:
            self.devices.cancel()
        await agent.abort_session("twin_stopped")
        await monitor.broadcast()

    async def speak(self, text: str, reply_to: str | None = None) -> None:
        try:
            await self._devices().hear(text, reply_to)
        except LookupError as e:
            raise TwinError(str(e)) from e

    async def fall(self) -> None:
        await self._require("pi").send("pi", "safety.alert", {"kind": "fall"})

    async def rfid(self, tag: str) -> None:
        devices = self._require("pi")
        devices.walk = None  # 직접 조작할 때는 걷기 결과도 버튼(walk)으로 보낸다. 앞서 돌린 시나리오의 결과를 쓰지 않는다.
        await devices.send("pi", "rfid.scanned", {"tag": tag})

    async def walk(self, kind: WalkKind) -> None:
        """출발 신호(trial.go)를 받은 지금 trial을 가상 Pi가 kind 결과로 걷는다."""
        devices = self._require("pi")
        st = agent.state
        trial_id = st.trial_id if st is not None else None
        condition = st.trial_condition if st is not None else None
        if trial_id is None or condition is None or not any(
            m["payload"]["trial_id"] == trial_id for m in devices.pi.of_type("trial.go")
        ):
            raise TwinError("출발 신호를 받은 걷기가 없습니다.")
        if not devices.start_walk(trial_id, {**GOOD_WALK[condition], **WALK_CHANGES[kind]}):
            raise TwinError("이미 걷는 중입니다.")

    async def answer_call(self, answered: bool) -> None:
        devices = self._require("temi")
        call = next((m for m in reversed(devices.temi.sent) if m["type"] == "temi.video_call"), None)
        if call is None:
            raise TwinError("걸려 온 영상통화가 없습니다.")
        await devices.send("temi", "video_call.result", {"staff_id": call["payload"]["staff_id"], "answered": answered})

    async def request_game(self, game_type: str) -> None:
        """Temi 화면의 게임 버튼을 누른다(가상 Temi). 누구 게임인지는 서버가 바로 전에 찍은 카드로 정한다."""
        await self._require("temi").send("temi", "game.request", {"game_type": game_type})

    async def goto(self, location: str) -> None:
        if agent.state is not None:
            raise TwinError("진행 중인 검사가 있습니다. 먼저 중지하세요.")
        if not await hub.send_device("temi", make("temi.goto", {"location": location})):
            raise TwinError("Temi가 연결돼 있지 않습니다.")

    async def judge_visit(self) -> None:
        """에이전트가 지금 찾아갈지 바로 판단한다(자동 판단 주기를 기다리지 않는다). 가드레일은 그대로 적용된다."""
        await agent.judge_visits("twin")

    async def visit_now(self) -> None:
        """가상 응답을 만들지 않고 연결된 기기로 A님 방문을 한 번 시작한다."""
        if self.running is not None:
            raise TwinError("시나리오가 진행 중입니다.")
        try:
            await agent.demo_visit(RFID["A"])
        except LookupError as e:
            raise TwinError(str(e)) from e

    async def set_visit_settings(self, revisit_minutes: float | None, auto_visit: bool | None) -> None:
        try:
            await agent.set_visit_settings(revisit_minutes=revisit_minutes, auto_visit=auto_visit)
        except ValueError as e:
            raise TwinError(str(e)) from e

    async def cancel_visit(self, plan_id: int) -> None:
        try:
            await agent.cancel_visit(plan_id)
        except LookupError as e:
            raise TwinError(str(e)) from e

    async def finish_game(self) -> None:
        game = monitor.world["game"]
        if not game or game.get("state") != "running":
            raise TwinError("진행 중인 게임이 없습니다.")
        device = "temi" if game.get("game_type") in TEMI_GAMES else "pi"
        await self._require(device).send(device, "game.completed", {"game_id": game["game_id"], **GAME_RESULT})

    def _require(self, device: str) -> VirtualDevices:
        devices = self._devices()
        if not devices.attached(device):
            raise TwinError(f"가상 {device}가 연결돼 있지 않습니다.")
        return devices


twin = Twin()
