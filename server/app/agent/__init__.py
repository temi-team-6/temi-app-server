"""검사 진행 에이전트.

흐름별로 파일을 나눴다. 기능 담당자는 자기 흐름 파일만 고치면 된다.
- core.py: 세션 상태, 기기·앱 전송, 관찰 기록·요청 생성 등 공통 도구
- walk.py: 보행 검사 진행과 기준선 비교
- care.py: 검사 중 발화, 안전 신호, 영상통화, 게임
- visit.py: 먼저 찾아가는 방문(언제 갈지 판단, 본인 확인, 검사 제안, 재방문 예약)
- guardian.py: 앱 답변 처리와 보호자 답변 판단
- ai.py: 검사 진행 AI의 프롬프트와 가드레일(판단 호출은 core.py의 _decide)
"""

from typing import Any

from pydantic import BaseModel, ValidationError

from ..hub import hub
from ..models import SessionStatus
from ..protocol import (
    EVENT_PAYLOADS,
    Arrived,
    Envelope,
    GameCompleted,
    GameFailed,
    GameRequest,
    GotoFailed,
    PresenceResult,
    RfidScanned,
    SafetyAlert,
    SayDone,
    SpeechHeard,
    TrialCompleted,
    TrialProgress,
    TrialReady,
    VideoCallResult,
    make,
)
from ..twin.monitor import monitor
from .core import log
from .guardian import GuardianFlow


class Agent(GuardianFlow):
    """검사 진행 에이전트. 검사 중 판단과 Temi 대사는 AI(ai.py)가 맡고, 안전·측정 판정·보호자 질문은 규칙이다.

    AI를 끄거나(AGENT_AI_ENABLED=false) 호출이 실패하면 같은 자리를 규칙대로 진행한다.
    """

    def snapshot(self) -> dict[str, Any]:
        """트윈 상태판에 보여 줄 진행 중인 검사의 단계."""
        st = self.state
        if st is None:
            return {"active": False, "visit": self.planner_snapshot()}
        if st.awaiting_say is not None and not st.said.is_set():
            waiting = "say_done"
        elif st.trial_id is not None and not st.ready.is_set():
            waiting = "trial.ready"
        elif st.moving_to is not None:
            waiting = "temi.arrived"
        else:
            waiting = None
        return {
            "active": True,
            "session_id": st.session_id,
            "resident_id": st.resident_id,
            "resident_name": st.resident_name,
            "mode": st.mode,
            "step": st.step,
            "trial_id": st.trial_id,
            "condition": st.trial_condition,
            "confirmed": st.confirmed,
            "waiting": waiting,
            "call_queue": [name for _, name in st.call_queue],
            "ai_decision": st.last_decision,
            "visit": self.planner_snapshot(),
        }

    async def abort_session(self, reason: str) -> None:
        if self.state is None:
            return
        await self._abort_trial(reason)
        await self._finish(SessionStatus.ABORTED, reason)

    async def handle(self, device: str, env: Envelope) -> None:
        await monitor.record("in", device, env.model_dump(mode="json"))
        if env.type == "ping":
            await hub.send_device(device, make("pong", reply_to=env.id))
            return
        model = EVENT_PAYLOADS.get(env.type)
        if model is None:
            await hub.send_device(device, make("error", {"message": f"unknown type {env.type}"}, reply_to=env.id))
            return
        try:
            payload: BaseModel = model.model_validate(env.payload)
        except ValidationError as e:
            await hub.send_device(device, make("error", {"message": str(e)}, reply_to=env.id))
            return
        match payload:
            case RfidScanned(tag=tag):
                await self._on_rfid(tag)
            case TrialReady(trial_id=trial_id):
                self._on_trial_ready(trial_id)
            case SayDone():
                self._temi_finished(env.reply_to)
                self._on_say_done(env.reply_to)
            case TrialCompleted():
                await self._on_trial_completed(payload)
            case GameCompleted():
                await self._on_game_completed(payload)
            case GameRequest():
                await self._on_game_request(payload)
            case GameFailed():
                await self._on_game_failed(payload)
            case SpeechHeard() if device == "pi" and self.state is not None and self.state.visit_temi_asr:
                log.info("ignored delayed Pi speech during a Temi visit")
            case SpeechHeard(text=text) if device == "temi" and hub.device_modes()["temi"] == "real":
                st = self.state
                if st is not None and st.temi_question is not None and st.temi_question == env.reply_to:
                    st.temi_question = None
                    await self._on_speech(text)
            case SpeechHeard(text=text) if device == "pi" and self._is_temi_echo(text):
                log.info("ignored Temi's own voice heard by the pi mic: %s", text)
            case SpeechHeard(text=text):
                await self._on_speech(text)
            case SafetyAlert():
                await self._on_safety(payload)
            case VideoCallResult():
                await self._on_video_call_result(payload)
            case Arrived():
                log.info("temi arrived at %s", payload.location)
                self._on_arrived(payload.location)
            case GotoFailed():
                log.warning("temi failed to reach %s: %s", payload.location, payload.reason)
                self._on_goto_failed(payload.location, payload.reason)
            case PresenceResult():
                self._on_presence(payload)
            case TrialProgress():
                pass
        await monitor.broadcast()


agent = Agent()
monitor.state_provider = agent.snapshot
