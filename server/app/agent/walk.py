"""보행 검사: 출발 동기화, 측정 유효성 판정과 재측정, 세 조건 완료 후 기준선 비교."""

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select

from .. import analysis, llm, stt
from ..config import settings
from ..db import SessionLocal
from ..hub import hub
from ..models import (
    Condition,
    ObservationSource,
    Priority,
    RequestKind,
    Resident,
    Role,
    SessionStatus,
    TestSession,
    Trial,
    TrialStatus,
)
from ..protocol import TrialCompleted, make
from ..queries import resident_sessions
from .core import AgentCore, SessionState, _log_task_error

log = logging.getLogger(__name__)


WALK_PLAN = (Condition.SINGLE, Condition.ANIMALS, Condition.COUNTDOWN)
MAX_ATTEMPTS = 3
INSTRUCTION = {
    Condition.SINGLE: "시작선에 서 주세요. 신호가 나면 평소 속도로 끝선까지 걸어가세요.",
    Condition.ANIMALS: "이번에는 걸으면서 생각나는 동물 이름을 계속 소리 내어 말해 주세요.",
    Condition.COUNTDOWN: "이번에는 걸으면서 100부터 1씩 거꾸로 세어 주세요.",
}
UNKNOWN_CARD_SAY = "등록되지 않은 카드예요. 선생님께 확인해 주세요."
SPEECH_WAIT_SAY = "말씀하신 내용을 확인하고 있어요. 잠시만 기다려 주세요."
RETRY_SAY = {
    "stopped": "중간에 멈추셨네요. 끝선까지 멈추지 말고 걸어 주세요.",
    "out_of_frame": "제가 잘 보지 못했어요. 표시된 선 안쪽으로 걸어 주세요.",
    "multiple_persons": "다른 분이 지나가셔서 다시 측정할게요.",
    "task_not_engaged": "말씀이 잘 들리지 않았어요. 걸으면서 소리 내어 계속 말해 주세요.",
    "no_measurement": "측정이 잘 되지 않았어요.",
    "no_person": "시작선 앞에 서 계신 모습이 보이지 않아요.",
    "early_start": "출발 신호를 듣고 걸어 주세요.",
    "interrupted": "다시 처음부터 해볼게요.",
}
# 관찰 기록은 보호자·요양사 앱에 그대로 보이므로 내부 코드(영어) 대신 쉬운 말로 적는다.
INVALID_LABEL = {
    "stopped": "중간에 멈추셔서",
    "out_of_frame": "카메라 밖으로 벗어나셔서",
    "multiple_persons": "다른 분이 함께 찍혀서",
    "task_not_engaged": "말씀이 들리지 않아서",
    "no_measurement": "측정이 되지 않아서",
    "no_person": "시작선에서 모습이 보이지 않아서",
    "early_start": "출발 신호 전에 걸으셔서",
    "interrupted": "중간에 끊겨서",
}
MOVE_SAY = "측정하는 자리로 갈게요. 천천히 따라와 주세요."
MOVE_FAILED_SAY = "측정하는 자리로 가지 못했어요. 선생님께 알릴게요."
DUAL_LABEL = {Condition.ANIMALS: "동물 이름 말하며 걷기", Condition.COUNTDOWN: "숫자 거꾸로 세며 걷기"}
CONDITION_LABEL = {Condition.SINGLE: "그냥 걷기", **DUAL_LABEL}
TOD_LABEL = {"morning": "오전", "afternoon": "오후", "evening": "저녁"}
EXPLAIN_SYSTEM = """너는 보행 검사 결과를 보호자에게 설명하는 짧은 글을 쓴다.
- 주어진 초안의 사실과 수치만 쓴다. 새 수치, 원인 추측, 해석을 더하지 않는다.
- 진단, 병명, 위험도 판단을 말하지 않는다.
- 이중과제 비용은 그냥 걸을 때보다 말하면서 걸을 때 얼마나 느려지는지(%)라는 점을 쉬운 말로 포함한다.
- 한국어 존댓말 2~3문장. 마지막은 진단이 아니며 최근 수면이나 컨디션을 여쭤 함께 판단하려 한다는 내용이다.
- 해설 문장만 답한다."""


def rule_explanation(result: dict[str, Any], confirmed: bool) -> str:
    parts = [
        f"{DUAL_LABEL[Condition(c)]} {result['checks'][c]['value']}%(개인 기준 {result['checks'][c]['threshold']}%)"
        for c in result["exceeded"]
    ]
    text = f"오늘 이중과제 보행 비용이 개인 기준보다 높았습니다: {', '.join(parts)}."
    if len(result["exceeded"]) >= 2:
        text += " 두 가지 과제에서 같은 경향이 나타났습니다."
    if confirmed:
        text += " 한 번 더 측정해도 같은 결과였습니다."
    if result["time_of_day_differs"]:
        text += (f" 평소({TOD_LABEL[result['usual_time_of_day']]})와 다른 시간대"
                 f"({TOD_LABEL[result['time_of_day']]})에 측정해 영향이 있을 수 있습니다.")
    return text + " 진단은 아니며, 최근 수면이나 컨디션을 여쭤 함께 판단하려고 합니다."


async def explain_walk(result: dict[str, Any], confirmed: bool) -> str:
    draft = rule_explanation(result, confirmed)
    written = await llm.complete(EXPLAIN_SYSTEM, f"초안: {draft}", tier="smart", max_tokens=300, timeout=8)
    return written or draft


class WalkFlow(AgentCore):
    async def start_session(self, resident_id: int, *, synthetic: bool = False) -> int:
        resident = await self._open_session(resident_id, synthetic=synthetic)
        greeting = await self._line("greet", "어르신이 카드를 찍어 오늘 보행 검사를 시작한다. 인사하고 검사를 시작한다고 말한다.",
                                    f"{resident.name}님, 안녕하세요. 오늘도 걷기 검사를 해볼게요.")
        await self._temi("temi.say", {"text": greeting})
        st = self._require_state()
        # 이동은 길게는 분 단위다. 카드 인식(Pi 메시지 처리)을 붙잡으면 그동안 Pi의 안전 신호가 밀리므로 따로 돈다.
        st.gate = asyncio.create_task(self._go_to_course())
        st.gate.add_done_callback(_log_task_error)
        return st.session_id

    async def _go_to_course(self) -> None:
        """Temi를 검사 자리(settings.walk_location)로 보내고, 도착하면 첫 걸기를 시작한다.

        카메라가 구간을 보는 자리가 아니면 측정이 의미 없으므로, 못 가면 검사를 열지 않고 요양사에게 알린다.
        Temi가 연결돼 있지 않거나 위치를 비워 두면 이동 없이 시작한다.
        """
        st = self._require_state()
        location = settings.walk_location
        if location and "temi" in hub.devices:
            st.mode = "moving"
            if self.temi_location is None or self.temi_location.casefold() != location.casefold():
                await self._temi("temi.say", {"text": MOVE_SAY})
            failure = await self._goto(location)
            if failure is not None:
                await self._observe(st.resident_id, ObservationSource.AGENT,
                                    "검사 자리로 이동하지 못해 검사를 시작하지 않았어요.",
                                    data={"location": location, "failure": failure})
                await self._temi("temi.say", {"text": MOVE_FAILED_SAY})
                await self._create_request(
                    st.resident_id, Role.STAFF, RequestKind.CHECK, Priority.NORMAL, "move_failed",
                    f"{st.resident_name}님 걸기 검사를 시작하려 했지만 Temi가 검사 자리로 가지 못했습니다"
                    f"({failure}). Temi 주변을 확인해 주세요.",
                )
                await self._finish(SessionStatus.ABORTED, f"move_failed: {failure}"[:200])
                return
        await self._start_trial(WALK_PLAN[0], attempt=1)

    async def _open_session(self, resident_id: int, *, synthetic: bool, announce: bool = True) -> Resident:
        """진행 중인 검사가 있으면 닫고 새 검사(세션)를 연다. 무엇을 할지는 부른 쪽이 정한다.

        먼저 찾아간 방문(visit.py)은 어르신이 검사를 받아들인 뒤에 알린다(announce=False, _announce_session).
        """
        async with SessionLocal() as db:
            resident = await db.get(Resident, resident_id)
            if resident is None:
                raise LookupError(f"resident {resident_id} not found")
            if self.state is not None:
                await self._finish(SessionStatus.ABORTED, "replaced_by_new_session")
            await self.close_orphaned_sessions("orphaned")
            session = TestSession(resident_id=resident.id, synthetic=synthetic)
            db.add(session)
            await db.commit()
            self.state = SessionState(session.id, resident.id, resident.name)
        if announce:
            await self._announce_session()
        return resident

    async def _announce_session(self) -> None:
        # 요양사 앱에 "○○님이 검사를 시작했어요" 알림을 띄우게 한다. 보호자에게는 보내지 않는다(끝난 결과만 받는다).
        st = self._require_state()
        await hub.send_apps(make("session.started", {"resident_id": st.resident_id, "session_id": st.session_id}),
                            role=Role.STAFF)

    async def _on_rfid(self, tag: str) -> None:
        async with SessionLocal() as db:
            resident = await db.scalar(select(Resident).where(Resident.rfid_tag == tag))
        if resident is None:
            await self._temi("temi.say", {"text": UNKNOWN_CARD_SAY})
            return
        self.last_card = (resident.id, time.monotonic())
        await self.start_session(resident.id, synthetic=getattr(hub.devices.get("pi"), "virtual", False))

    async def _start_trial(self, condition: Condition, attempt: int) -> None:
        st = self._require_state()
        async with SessionLocal() as db:
            trial = Trial(session_id=st.session_id, condition=condition, attempt=attempt)
            db.add(trial)
            await db.commit()
        self._cancel_gate()
        st.mode = "walk"
        st.trial_id = trial.id
        st.trial_condition = condition.value
        st.trial_attempt = attempt
        st.ready = asyncio.Event()
        await self._pi("trial.start", {"trial_id": trial.id, "condition": condition.value, "attempt": attempt})
        await self._temi("temi.show", {"screen": "walk", "condition": condition.value, "attempt": attempt})
        st.gate = asyncio.create_task(self._run_gate(trial.id, condition))
        st.gate.add_done_callback(_log_task_error)

    async def _run_gate(self, trial_id: int, condition: Condition) -> None:
        st = self._require_state()
        await self._say_and_wait(INSTRUCTION[condition])
        for prompt in range(settings.ready_prompts + 1):
            try:
                await asyncio.wait_for(st.ready.wait(), settings.ready_timeout_s)
                break
            except TimeoutError:
                if prompt == settings.ready_prompts:
                    await self._fail_trial(trial_id, "no_person")
                    return
                await self._say_and_wait("시작선 앞에 서 주세요.")
        if condition != Condition.SINGLE:
            await self._say_and_wait("지금부터 말하기를 시작하세요.")
            await asyncio.sleep(settings.lead_in_s)
        # 출발 신호는 참가자가 "출발하세요"를 듣는 때와 맞아야 한다. 대기열에 AI 대답이 남아 있으면 그 뒤에 나오므로 먼저 끝낸다.
        await self._until_temi_quiet()
        await self._temi("temi.say", {"text": "출발하세요."})
        await self._pi("trial.go", {"trial_id": trial_id})

    async def _say_and_wait(self, text: str) -> None:
        st = self._require_state()
        st.said = asyncio.Event()
        st.awaiting_say = await self._temi("temi.say", {"text": text})
        try:
            await asyncio.wait_for(st.said.wait(), settings.say_done_timeout_s)
        except TimeoutError:
            log.warning("temi.say_done not received within %ss, continuing", settings.say_done_timeout_s)

    def _on_trial_ready(self, trial_id: int) -> None:
        if self.state is not None and self.state.trial_id == trial_id:
            self.state.ready.set()

    def _on_say_done(self, reply_to: str | None) -> None:
        if self.state is not None and reply_to is not None and reply_to == self.state.awaiting_say:
            self.state.said.set()

    async def _fail_trial(self, trial_id: int, reason: str) -> None:
        st = self._require_state()
        st.trial_id = None
        await self._pi("trial.abort", {"trial_id": trial_id, "reason": reason})
        async with SessionLocal() as db:
            trial = await db.get(Trial, trial_id)
            assert trial is not None
            trial.status = TrialStatus.INVALID
            trial.invalid_reason = reason
            trial.completed_at = datetime.now(UTC)
            await db.commit()
        await self._after_trial(trial.condition, trial.attempt, reason)

    async def _on_trial_completed(self, m: TrialCompleted) -> None:
        st = self.state
        if st is None or st.trial_id != m.trial_id:
            log.warning("ignored trial.completed for inactive trial %s", m.trial_id)
            return
        self._cancel_gate()
        if m.speech_upload and m.word_count is None and stt.enabled() and st.trial_condition != Condition.SINGLE.value:
            # 걸음 측정은 끝났고, Pi가 올린 녹음을 서버가 받아 적어 단어 수를 셀 때까지 판정을 미룬다.
            # 기다리는 동안 Pi의 다른 메시지(안전 신호 등)를 막지 않도록 따로 돌린다. 중단되면 이 작업도 취소된다.
            st.gate = asyncio.create_task(self._complete_trial(m, wait_for_speech=True))
            st.gate.add_done_callback(_log_task_error)
            return
        await self._complete_trial(m)

    async def _complete_trial(self, m: TrialCompleted, *, wait_for_speech: bool = False) -> None:
        st = self._require_state()
        if wait_for_speech:
            done = self._speech_done.setdefault(m.trial_id, asyncio.Event())
            say_after = min(settings.stt_wait_say_s, settings.stt_wait_s)
            if not await _set_within(done, say_after):
                if settings.stt_wait_s > say_after:  # 받아 적기는 길게는 30초 넘게 걸린다
                    await self._temi("temi.say", {"text": SPEECH_WAIT_SAY})
                if not await _set_within(done, settings.stt_wait_s - say_after):
                    log.warning("no speech transcript for trial %s within %ss, judging without it",
                                m.trial_id, settings.stt_wait_s)
        self._speech_done.pop(m.trial_id, None)
        async with SessionLocal() as db:
            trial = await db.get(Trial, m.trial_id)
            assert trial is not None
            if m.word_count is None and trial.word_count is not None:  # 서버가 받아 적어 센 값
                m = m.model_copy(update={"word_count": trial.word_count, "error_count": trial.error_count})
            reason = analysis.invalid_reason(trial.condition, m)
            for key in ("speed_mps", "duration_s", "stopped", "max_persons", "min_confidence", "word_count",
                        "error_count"):
                setattr(trial, key, getattr(m, key))
            trial.raw = {**(trial.raw or {}), **m.raw}
            trial.completed_at = datetime.now(UTC)
            trial.status = TrialStatus.INVALID if reason else TrialStatus.VALID
            trial.invalid_reason = reason
            await db.commit()
        st.trial_id = None
        await self._after_trial(trial.condition, trial.attempt, reason)

    async def _after_trial(self, condition: Condition, attempt: int, reason: str | None) -> None:
        """무효 사유는 규칙이 정하고, 다시 재지 건너뛸지와 그 말은 AI가 정한다. 다시 재는 횟수는 MAX_ATTEMPTS를 넘지 못한다."""
        st = self._require_state()
        if reason is None:
            await self._next_condition()
            return
        actions = {"skip": "이 걷기는 오늘 건너뛰고 다음으로 넘어간다"}
        if attempt < MAX_ATTEMPTS:
            actions = {"retry": f"같은 걷기를 다시 잰다(최대 {MAX_ATTEMPTS}회)", **actions}
        decision = await self._decide(
            "invalid_trial",
            f"{CONDITION_LABEL[condition]} {attempt}회째 측정이 무효다(사유 {reason}). 규칙 대사라면: '{RETRY_SAY[reason]}'",
            actions,
        )
        action = decision.action if decision else ("retry" if "retry" in actions else "skip")
        if action == "retry":
            await self._temi("temi.say", {"text": decision.say if decision else RETRY_SAY[reason] + " 다시 해볼게요."})
            await self._start_trial(condition, attempt + 1)
            return
        why = INVALID_LABEL.get(reason, "측정이 제대로 되지 않아서")
        await self._observe(st.resident_id, ObservationSource.AGENT,
                            f"{CONDITION_LABEL[condition]}를 {attempt}번 재 봤지만 {why} 오늘은 건너뛰었어요.",
                            data={"condition": condition.value, "reason": reason, "attempts": attempt,
                                  "ai_reason": decision.reason if decision else None})
        await self._temi("temi.say", {"text": decision.say if decision else "이 걷기는 오늘 건너뛸게요."})
        await self._next_condition()

    async def _next_condition(self) -> None:
        st = self._require_state()
        st.step += 1
        if st.step < len(WALK_PLAN):
            await self._start_trial(WALK_PLAN[st.step], attempt=1)
        else:
            await self._finish_walk()

    async def _assess_walk(self) -> dict[str, Any]:
        st = self._require_state()
        async with SessionLocal() as db:
            sessions = await resident_sessions(db, st.resident_id)
        current = next(s for s in sessions if s.id == st.session_id)
        today = analysis.dual_task_cost(current.trials)
        tod = analysis.time_of_day(current.started_at)
        past = [s for s in sessions if s.id != st.session_id and s.status == SessionStatus.COMPLETED]
        same_tod = [s for s in past if analysis.time_of_day(s.started_at) == tod]
        reference = same_tod if len(same_tod) >= analysis.BASELINE_MIN_N else past
        usual = analysis.usual_time_of_day(analysis.time_of_day(s.started_at) for s in past)
        checks: dict[str, Any] = {}
        for cond, value in today.items():
            if value is None:
                continue
            history = [v for s in reference if (v := analysis.dual_task_cost(s.trials)[cond]) is not None]
            checks[cond] = analysis.baseline_check(history, value)
        return {
            "dual_task_cost": today,
            "time_of_day": tod,
            "same_time_of_day": reference is same_tod,
            "usual_time_of_day": usual,
            "time_of_day_differs": reference is not same_tod and usual is not None and usual != tod,
            "checks": checks,
            "measured": list(checks),
            "exceeded": [c for c, chk in checks.items() if chk["exceeded"]],
        }

    async def _finish_walk(self) -> None:
        """확인 후 판단(기획서 6장). 측정한 이중과제 조건이 모두 기준을 넘을 때만 보호자에게 묻는다.

        한 조건만 넘으면 그 조건을 한 번 더 측정하고, 그래도 두 조건이 일치하지 않으면 관찰만 이어간다.
        판단은 규칙으로 하고, LLM은 보호자에게 보낼 해설 문장만 쓴다.
        """
        st = self._require_state()
        result = await self._assess_walk()
        exceeded, measured = result["exceeded"], result["measured"]
        consistent = bool(exceeded) and set(exceeded) == set(measured) and (len(measured) >= 2 or st.confirmed)
        if exceeded and not consistent and not st.confirmed:
            st.confirmed = True
            condition = Condition(exceeded[0])
            await self._observe(st.resident_id, ObservationSource.AGENT,
                                f"{DUAL_LABEL[condition]}만 개인 기준보다 높아 한 번 더 측정해 확인한다.", data=result)
            await self._temi("temi.say", {"text": await self._line(
                "recheck", f"{DUAL_LABEL[condition]}을 한 번 더 쟰다. 결과 해석은 말하지 않는다.",
                "한 번 더 확인해 볼게요.")})
            await self._start_trial(condition, attempt=await self._next_attempt(condition))
            return
        await self._temi("temi.say", {"text": await self._line(
            "closing", "오늘 보행 검사를 모두 마쳤다. 수고를 칭찬한다. 결과 해석은 말하지 않는다.",
            "오늘 걷기 검사를 모두 마쳤어요. 수고하셨어요.")})
        if consistent:
            explanation = await explain_walk(result, st.confirmed)
            labels = ", ".join(DUAL_LABEL[Condition(c)] for c in exceeded)
            await self._observe(st.resident_id, ObservationSource.AGENT,
                                f"이중과제 비용이 개인 기준보다 높음({labels}). 보호자에게 최근 상태를 묻는다.",
                                data={**result, "explanation": explanation})
            tod_note = " 평소와 다른 시간대에 측정했습니다." if result["time_of_day_differs"] else ""
            await self._create_request(
                st.resident_id, Role.GUARDIAN, RequestKind.QUESTION, Priority.NORMAL, "condition_check",
                f"{st.resident_name}님의 오늘 걷기 검사 결과가 평소와 조금 달랐습니다.{tod_note} "
                "이번 주 수면이나 컨디션에 변화가 있었나요?",
                options=["잠을 잘 못 주무셨어요", "평소와 같아요", "요즘 길을 자주 헤매세요"],
                explanation=explanation,
            )
        elif exceeded:
            await self._observe(st.resident_id, ObservationSource.AGENT,
                                "확인 재측정 후에도 한 과제에서만 기준보다 높아, 보호자 질문 없이 관찰을 이어간다.",
                                data=result)
        elif st.confirmed:
            await self._observe(st.resident_id, ObservationSource.AGENT,
                                "확인 재측정에서 기준 범위로 돌아와 일시적 차이로 본다.", data=result)
        else:
            await self._observe(st.resident_id, ObservationSource.AGENT, "보행 검사 결과가 개인 기준 범위 안", data=result)
        await self._finish(SessionStatus.COMPLETED, None)

    async def _next_attempt(self, condition: Condition) -> int:
        st = self._require_state()
        async with SessionLocal() as db:
            last = await db.scalar(
                select(func.max(Trial.attempt)).where(Trial.session_id == st.session_id, Trial.condition == condition)
            )
        return (last or 0) + 1

    async def _abort_trial(self, reason: str) -> tuple[Condition, int]:
        st = self._require_state()
        self._cancel_gate()
        trial_id, st.trial_id = st.trial_id, None
        if trial_id is None:
            return WALK_PLAN[min(st.step, len(WALK_PLAN) - 1)], 0
        await self._pi("trial.abort", {"trial_id": trial_id, "reason": reason})
        async with SessionLocal() as db:
            trial = await db.get(Trial, trial_id)
            assert trial is not None
            trial.status = TrialStatus.ABORTED
            trial.invalid_reason = reason[:50]
            trial.completed_at = datetime.now(UTC)
            await db.commit()
        return trial.condition, trial.attempt


async def _set_within(event: asyncio.Event, seconds: float) -> bool:
    try:
        await asyncio.wait_for(event.wait(), seconds)
    except TimeoutError:
        return False
    return True
