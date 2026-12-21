"""먼저 찾아가는 방문: 에이전트가 언제 찾아갈지 정하고, 어르신 자리로 가서 먼저 말을 걸고, 본인을 확인한 뒤 검사를 권한다.

- 판단: 예약된 재방문 시각이 되면 찾아간다(규칙). 그 밖에는 AI가 기록(마지막 검사, 최근 관찰 기록, 평소 시간대, 오늘
  방문 횟수)을 보고 지금 갈지 정하고 이유를 남긴다. 트윈 시연은 판단과 하루 상한을 거치지 않고 한 번만 찾아간다.
- 가드레일(규칙): 다른 검사 중, Temi 끊김, 방문 시간(visit_hours) 밖, 하루 상한(visit_max_per_day)이면 가지 않는다.
  안전 신호와 통증은 검사 때와 같은 규칙으로 처리한다.
- 방문: Temi를 어르신 자리(Resident.visit_location)로 보내고, Pi 카메라로 자리에 사람이 있는지 본 뒤 먼저 말을 건다.
  이름이나 카드로 본인을 확인하고 검사를 권한다. 수락하면 보행 검사로 넘어가고, 나중에 하자고 하거나 대답이 없거나
  자리에 없으면 재방문 간격(트윈에서 설정) 뒤로 다시 찾아가기를 예약한다.
"""

import asyncio
import logging
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from .. import analysis
from ..config import settings
from ..db import SessionLocal
from ..hub import hub
from ..models import (
    AgentSetting,
    GameType,
    ObservationSource,
    Priority,
    RequestKind,
    Resident,
    Role,
    SessionStatus,
    VisitPlan,
    VisitStatus,
)
from ..protocol import PresenceResult
from ..queries import resident_sessions
from ..twin.monitor import monitor
from .ai import Context
from .care import PAIN_ASK, PAIN_WORDS, REFUSE_WORDS, CareFlow
from .core import SessionState, _letters, _log_task_error
from .walk import UNKNOWN_CARD_SAY, WALK_PLAN

log = logging.getLogger(__name__)

VISIT_DEFAULTS: dict[str, Any] = {"revisit_minutes": 3.0, "auto_visit": True}
REVISIT_MINUTES_RANGE = (1.0, 240.0)
# 어르신의 대답을 기다리는 단계. visit_moving 동안 들린 말은 Temi가 움직이는 중이라 버린다.
TALK_MODES = ("visit_identity", "visit_offer")
# 한 단계(본인 확인, 검사 제안)에서 묻는 최대 횟수. 대답이 없거나 못 알아들어 다시 묻는 것도 센다.
# 상한이 없으면 Pi 마이크가 잡음을 들을 때마다 끌없이 다시 물었다(2026-12-21).
MAX_ASKS = 3
YES_WORDS = ("네", "예", "응", "그래", "좋아", "할게", "해요", "해볼게", "할래")
LATER_WORDS = ("이따", "나중", "있다가", "피곤", "좀 쉬", "바빠", "바쁘", "지금은")
GREET_SAY = "{name}님, 안녕하세요. 걷기 검사를 도와드리는 로봇이에요. 성함을 말씀해 주시거나 카드를 대 주시겠어요?"
ASK_AGAIN_SAY = "제 말이 들리세요? 성함을 말씀해 주시거나 카드를 대 주세요."
OFFER_SAY = "{name}님, 반가워요. 오늘 컨디션은 어떠세요? 괜찮으시면 같이 걷기 검사를 해볼까요?"
OFFER_AGAIN_SAY = "괜찮으시면 같이 걷기 검사를 해볼까요?"
WRONG_CARD_SAY = "{other}님 카드네요. 저는 {name}님을 찾아왔어요. {name}님 카드를 대 주시겠어요?"
WRONG_PERSON_SAY = "그러시군요. {name}님을 찾아왔어요. 방해해서 죄송해요."
LATER_SAY = "알겠어요. {minutes}분 뒤에 다시 올게요."
NO_REPLY_SAY = "지금은 바쁘신가 봐요. {minutes}분 뒤에 다시 올게요."
UNCLEAR_SAY = "제가 말씀을 잘 알아듣지 못했어요. {minutes}분 뒤에 다시 올게요."
NO_REPLY = ("대답이 없으셔서", NO_REPLY_SAY, "visit_no_reply")
UNCLEAR = ("말씀을 알아듣지 못해", UNCLEAR_SAY, "visit_unclear")
GAME_SAY = "그럼 걷기 대신 앉아서 하는 게임을 해볼게요."
MOVE_FAILED_SAY = "찾아가는 길이 막혔어요. 선생님께 알릴게요."
PAIN_LISTEN_S = 120.0
TOD_LABEL = {"morning": "오전", "afternoon": "오후", "evening": "저녁"}
# 시연용 이름은 발음·반복을 허용하되 "A가 아니에요", "B A" 같은 말은 자동 확인하지 않는다.
A_ANSWER = re.compile(r"(?:네|예)?(?:저는|제가|제이름은)?(?:a|에이)+(?:입니다|예요|이에요|에요|요)?")
# 영문 이름은 말로 하면 한글 소리로 받아 적힌다(A → 에이, 2026-12-21). 시험용 어르신 이름이 A, B다.
LETTER_SOUNDS = dict(zip("abcdefghijklmnopqrstuvwxyz", (
    "에이", "비", "씨", "디", "이", "에프", "지", "에이치", "아이", "제이", "케이", "엘", "엠",
    "엔", "오", "피", "큐", "알", "에스", "티", "유", "브이", "더블유", "엑스", "와이", "제트"), strict=True))


def spoken_name(name: str) -> str:
    """이름을 말했을 때 받아 적힐 글자. 영문은 읽는 소리로 바꾼다(A → 에이)."""
    return "".join(LETTER_SOUNDS.get(ch, ch) for ch in _letters(name).lower())


def _tz() -> ZoneInfo:
    return ZoneInfo(settings.timezone)


def within_visit_hours(now: datetime) -> bool:
    start, end = (int(h) for h in settings.visit_hours.split("-"))
    return start <= now.astimezone(_tz()).hour < end


def offer_rule(text: str) -> str:
    """AI 판단이 없을 때 검사 제안에 대한 대답을 고른다."""
    if any(w in text for w in PAIN_WORDS):
        return "ask_pain"
    if any(w in text for w in LATER_WORDS):
        return "later"
    if any(w in text for w in REFUSE_WORDS) or "안 할" in text or "싫" in text:
        return "decline"
    if any(w in text for w in YES_WORDS):
        return "start_test"
    return "reply"


class VisitFlow(CareFlow):
    def __init__(self) -> None:
        super().__init__()
        self.visit_settings: dict[str, Any] = dict(VISIT_DEFAULTS)
        # 트윈에 보여 줄 예정된 방문과 마지막 방문 판단
        self.visit_plans: list[dict[str, Any]] = []
        self.last_visit_judgment: dict[str, Any] | None = None
        self._planner: asyncio.Task[None] | None = None
        self._last_auto_judge = time.monotonic()
        self._presence: dict[str, asyncio.Future[PresenceResult]] = {}
        self._starting_visit = False

    def planner_snapshot(self) -> dict[str, Any]:
        return {**self.visit_settings, "plans": self.visit_plans, "last_judgment": self.last_visit_judgment}

    async def load_visits(self) -> None:
        async with SessionLocal() as db:
            rows = await db.scalars(select(AgentSetting).where(AgentSetting.key.in_(VISIT_DEFAULTS)))
            stored = {row.key: row.value for row in rows}
        self.visit_settings = {**VISIT_DEFAULTS, **stored}
        await self._refresh_plans()

    async def set_visit_settings(self, *, revisit_minutes: float | None = None, auto_visit: bool | None = None) -> None:
        changes: dict[str, Any] = {}
        if revisit_minutes is not None:
            low, high = REVISIT_MINUTES_RANGE
            if not low <= revisit_minutes <= high:
                raise ValueError(f"재방문 간격은 {low:g}~{high:g}분이어야 합니다.")
            changes["revisit_minutes"] = revisit_minutes
        if auto_visit is not None:
            changes["auto_visit"] = auto_visit
            self._last_auto_judge = time.monotonic()
        async with SessionLocal() as db:
            for key, value in changes.items():
                await db.merge(AgentSetting(key=key, value=value))
            await db.commit()
        self.visit_settings.update(changes)
        await monitor.broadcast()

    async def cancel_visit(self, plan_id: int) -> None:
        async with SessionLocal() as db:
            plan = await db.get(VisitPlan, plan_id)
            if plan is None or plan.status != VisitStatus.PENDING:
                raise LookupError("예정된 방문이 아닙니다.")
            plan.status = VisitStatus.CANCELLED
            await db.commit()
        await self._refresh_plans()

    async def _refresh_plans(self) -> None:
        async with SessionLocal() as db:
            rows = (await db.execute(
                select(VisitPlan, Resident.name).join(Resident, Resident.id == VisitPlan.resident_id)
                .where(VisitPlan.status == VisitStatus.PENDING).order_by(VisitPlan.due_at)
            )).all()
        self.visit_plans = [{"id": p.id, "resident_id": p.resident_id, "resident_name": name,
                             "due_at": p.due_at.isoformat(), "reason": p.reason} for p, name in rows]
        await monitor.broadcast()

    async def _schedule_revisit(self, resident_id: int, why: str) -> int:
        """재방문 간격 뒤로 다시 찾아가기를 예약하고 그 간격(분)을 돌려준다."""
        minutes = float(self.visit_settings["revisit_minutes"])
        async with SessionLocal() as db:
            db.add(VisitPlan(resident_id=resident_id, due_at=datetime.now(UTC) + timedelta(minutes=minutes),
                             reason=f"재방문: {why}"))
            await db.commit()
        await self._refresh_plans()
        return round(minutes)

    async def _visits_today(self, resident_id: int) -> int:
        midnight = datetime.now(_tz()).replace(hour=0, minute=0, second=0, microsecond=0)
        async with SessionLocal() as db:
            return int(await db.scalar(
                select(func.count()).select_from(VisitPlan).where(
                    VisitPlan.resident_id == resident_id, VisitPlan.status == VisitStatus.DONE,
                    VisitPlan.done_at >= midnight)
            ) or 0)

    def start_planner(self) -> None:
        self._planner = asyncio.create_task(self._plan_forever())

    def stop_planner(self) -> None:
        if self._planner is not None:
            self._planner.cancel()

    async def _plan_forever(self) -> None:
        while True:
            await asyncio.sleep(settings.visit_check_s)
            try:
                await self.check_visits()
            except Exception:
                log.exception("visit planning failed")

    async def check_visits(self) -> None:
        """예약 시각이 된 방문이 있으면 찾아가고, 없으면 자동 방문이 켜져 있을 때 주기마다 갈지 판단한다."""
        async with SessionLocal() as db:
            due = await db.scalar(select(VisitPlan).where(
                VisitPlan.status == VisitStatus.PENDING, VisitPlan.due_at <= datetime.now(UTC)
            ).order_by(VisitPlan.due_at).limit(1))
        if due is not None:
            async with SessionLocal() as db:
                resident = await db.get(Resident, due.resident_id)
            await self._judged(resident, "visit_now", due.reason, "rule", "plan")
            await self._try_visit(due.resident_id, due.reason, due.id)
        elif (self.visit_settings["auto_visit"]
              and time.monotonic() - self._last_auto_judge >= settings.visit_judge_min * 60):
            await self.judge_visits("auto")

    async def judge_visits(self, trigger: str) -> dict[str, Any]:
        """찾아갈 자리가 정해진 어르신마다 지금 갈지 판단한다. 가드레일은 규칙, 갈지와 이유는 AI다."""
        self._last_auto_judge = time.monotonic()
        async with SessionLocal() as db:
            residents = list(await db.scalars(
                select(Resident).where(Resident.visit_location.is_not(None)).order_by(Resident.id)
            ))
        if not residents:
            return await self._judged(None, "wait", "찾아갈 자리가 정해진 어르신이 없다.", "rule", trigger)
        judgment: dict[str, Any] = {}
        for resident in residents:
            judgment = await self._judge(resident, trigger)
            if judgment["action"] == "visit_now":
                break
        return judgment

    async def _judge(self, resident: Resident, trigger: str) -> dict[str, Any]:
        blocked = self._blocked()
        if blocked is None and await self._visits_today(resident.id) >= settings.visit_max_per_day:
            blocked = f"오늘 이미 {settings.visit_max_per_day}번 찾아갔다."
        if blocked is not None:
            return await self._judged(resident, "wait", blocked, "rule", trigger)
        facts, tested_today = await self._visit_facts(resident)
        actions = {
            "visit_now": "지금 어르신 자리로 찾아가 먼저 인사하고 걷기 검사를 권한다. say에는 도착해서 건넬 첫 인사와 "
                         "본인 확인(성함을 말씀하시거나 카드를 대 달라는 부탁)을 쓴다",
            "wait": "지금은 찾아가지 않는다(say는 빈 문자열)",
        }
        decision = None
        if self._ai_on():
            ctx = Context(resident.name, "방문 판단(검사 전)", [], await self._recent_notes(resident.id))
            decision, _ = await self._ask_ai("visit_plan", facts, actions, ctx, None)
        if decision is not None:
            action, reason, by, opening = decision.action, decision.reason, "ai", decision.say or None
        else:
            action = "wait" if tested_today else "visit_now"
            reason = "오늘 이미 걷기 검사를 했다." if tested_today else "오늘 아직 걷기 검사를 하지 않았다."
            by, opening = "rule", None
        judged = await self._judged(resident, action, reason, by, trigger)
        if action == "visit_now":
            await self.visit_now(resident.id, reason, opening=opening)
        return judged

    async def visit_now(self, resident_id: int, reason: str, *, opening: str | None = None) -> None:
        async with SessionLocal() as db:
            plan = VisitPlan(resident_id=resident_id, due_at=datetime.now(UTC), reason=reason)
            db.add(plan)
            await db.commit()
        await self._try_visit(resident_id, reason, plan.id, opening=opening)

    async def _judged(self, resident: Resident | None, action: str, reason: str, by: str,
                      trigger: str) -> dict[str, Any]:
        self.last_visit_judgment = {
            "at": datetime.now(UTC).isoformat(), "trigger": trigger, "by": by, "action": action, "reason": reason,
            "resident_id": resident.id if resident else None, "resident_name": resident.name if resident else None,
        }
        log.info("visit judgment: %s", self.last_visit_judgment)
        await monitor.broadcast()
        return self.last_visit_judgment

    async def demo_visit(self, tag: str) -> None:
        """시연은 지금만 실행한다. 실패해도 실행 대기 중인 방문을 남기지 않는다."""
        async with SessionLocal() as db:
            resident = await db.scalar(select(Resident).where(Resident.rfid_tag == tag))
        if resident is None or not (resident.visit_location or "").strip():
            raise LookupError("A님의 방문 위치가 설정되지 않았습니다.")
        if blocked := self._blocked():
            raise LookupError(blocked)
        await self._start_visit(resident.id, "트윈 시연", None, opening=None)

    def _blocked(self) -> str | None:
        """지금 찾아갈 수 없는 이유(가드레일). 나중에는 갈 수 있으니 예약은 그대로 둔다. 없으면 None."""
        if self._starting_visit or self.state is not None:
            return "다른 검사가 진행 중이다."
        if "temi" not in hub.devices:
            return "Temi가 연결돼 있지 않다."
        if not within_visit_hours(datetime.now(UTC)):
            return f"방문 시간({settings.visit_hours}시)이 아니다."
        return None

    async def _visit_facts(self, resident: Resident) -> tuple[str, bool]:
        async with SessionLocal() as db:
            sessions = await resident_sessions(db, resident.id)
        now = datetime.now(_tz())
        walks = [s for s in sessions if s.status == SessionStatus.COMPLETED and s.trials]
        last = max(walks, key=lambda s: s.started_at, default=None)
        tested_today = last is not None and last.started_at.astimezone(_tz()).date() == now.date()
        usual = analysis.usual_time_of_day(analysis.time_of_day(s.started_at) for s in walks)
        lines = [f"지금 {now:%H:%M}({TOD_LABEL[analysis.time_of_day(now)]})."]
        if last is None:
            lines.append("아직 끝낸 걷기 검사가 없다.")
        else:
            days = (now.date() - last.started_at.astimezone(_tz()).date()).days
            when = "오늘" if days == 0 else f"{days}일 전"
            lines.append(f"마지막 걷기 검사는 {when} {last.started_at.astimezone(_tz()):%H:%M}.")
        if usual is not None:
            lines.append(f"평소 검사 시간대는 {TOD_LABEL[usual]}.")
        lines.append(f"오늘 찾아간 횟수 {await self._visits_today(resident.id)}번"
                     f"(하루 최대 {settings.visit_max_per_day}번).")
        return " ".join(lines) + " 지금 찾아가 검사를 권할지 정한다.", tested_today

    async def _try_visit(self, resident_id: int, reason: str, plan_id: int, *, opening: str | None = None) -> None:
        """예약한 방문을 실행한다. 하루 상한을 넘었으면 예약을 취소하고, 지금만 안 되면 그대로 둔다."""
        if await self._visits_today(resident_id) >= settings.visit_max_per_day:
            log.info("visit %s cancelled: over the daily limit", plan_id)
            async with SessionLocal() as db:
                plan = await db.get(VisitPlan, plan_id)
                if plan is not None:
                    plan.status = VisitStatus.CANCELLED
                    await db.commit()
            await self._refresh_plans()
            return
        blocked = self._blocked()
        if blocked is not None:
            log.info("visit %s postponed: %s", plan_id, blocked)
            await self._refresh_plans()
            return
        await self._start_visit(resident_id, reason, plan_id, opening=opening)

    async def _start_visit(self, resident_id: int, reason: str, plan_id: int | None, *, opening: str | None) -> None:
        # 세션이 생성되기 전에도 연속 클릭이나 예약 실행이 중복으로 시작하지 못하게 한다.
        self._starting_visit = True
        try:
            resident = await self._open_session(resident_id, synthetic=getattr(hub.devices.get("pi"), "virtual", False),
                                                announce=False)
        finally:
            self._starting_visit = False
        st = self._require_state()
        st.mode = "visit_moving"
        # 가상 Pi 시나리오는 Pi가 참가자 답변을 대신 보낸다.
        modes = hub.device_modes()
        st.visit_temi_asr = modes["temi"] == "real" and (plan_id is None or modes["pi"] != "virtual")
        if plan_id is None:
            st.demo_visit = True
            await self._judged(resident, "visit_now", reason, "manual", "demo")
        else:
            async with SessionLocal() as db:
                plan = await db.get(VisitPlan, plan_id)
                if plan is not None:
                    plan.status, plan.done_at, plan.session_id = VisitStatus.DONE, datetime.now(UTC), st.session_id
                    await db.commit()
            await self._refresh_plans()
            await self._observe(resident_id, ObservationSource.AGENT, f"{resident.name}님을 찾아가요. 이유: {reason}",
                                data={"reason": reason, "location": resident.visit_location})
        if self._superseded(st, "visit_moving"):
            return
        st.gate = asyncio.create_task(self._arrive(resident, opening))
        st.gate.add_done_callback(_log_task_error)

    async def _arrive(self, resident: Resident, opening: str | None) -> None:
        st = self._require_state()
        location = resident.visit_location
        assert location is not None
        if self.temi_location is None or self.temi_location.casefold() != location.casefold():
            failure = await self._goto(location)
            if failure is not None:
                await self._temi("temi.say", {"text": MOVE_FAILED_SAY})
                await self._create_request(
                    st.resident_id, Role.STAFF, RequestKind.CHECK, Priority.NORMAL, "move_failed",
                    f"{st.resident_name}님을 찾아가려 했지만 Temi가 '{location}'에 가지 못했습니다({failure}). "
                    "Temi 주변을 확인해 주세요.",
                )
                await self._finish(SessionStatus.ABORTED, f"visit_move_failed: {failure}"[:200])
                return
        if await self._count_people() == 0:
            await self._end_visit_later("자리에 계시지 않아", None, end_reason="visit_absent")
            return
        st.mode, st.visit_asks = "visit_identity", 0
        await self._visit_ask(opening or GREET_SAY.format(name=resident.name))

    async def _count_people(self) -> int | None:
        """Pi 카메라로 지금 화면에 보이는 사람 수. Pi가 없거나 답하지 않으면 None(확인 없이 말을 건다)."""
        if "pi" not in hub.devices:
            return None
        request_id = uuid4().hex
        answer: asyncio.Future[PresenceResult] = asyncio.get_running_loop().create_future()
        self._presence[request_id] = answer
        try:
            await self._pi("presence.check", {"request_id": request_id})
            return (await asyncio.wait_for(answer, settings.presence_timeout_s)).persons
        except TimeoutError:
            log.warning("no presence.result within %ss, talking without it", settings.presence_timeout_s)
            return None
        finally:
            self._presence.pop(request_id, None)

    def _on_presence(self, m: PresenceResult) -> None:
        answer = self._presence.get(m.request_id)
        if answer is not None and not answer.done():
            answer.set_result(m)

    async def _visit_ask(self, text: str, gave_up: tuple[str, str, str] = NO_REPLY) -> None:
        """묻는다. 이 단계에서 이미 MAX_ASKS번 물었으면 더 묻지 않고 gave_up(이유, 대사, 끝난 이유)으로 재방문을 예약한다."""
        st = self._require_state()
        if st.visit_asks >= MAX_ASKS:
            why, say, end_reason = gave_up
            await self._end_visit_later(why, say, end_reason=end_reason)
            return
        st.visit_asks += 1
        st.temi_question = None
        st.gate = asyncio.create_task(self._ask_then_listen(st, st.mode, text))
        st.gate.add_done_callback(_log_task_error)

    async def _ask_then_listen(self, st: SessionState, mode: str, text: str) -> None:
        """실기에서는 Temi가 직접 묻고 듣는다. 가상 Pi 경로만 발화 완료 후 듣기를 연다."""
        await self._pi("listen.stop", {})
        if self._superseded(st, mode):
            return
        st.heard.clear()
        if st.visit_temi_asr:
            # ask는 say_done이 없다. 답은 즉시 받고, 무응답 판정에만 질문 재생 시간을 더한다.
            await self._temi("temi.ask", {"text": text})
            await asyncio.sleep(settings.say_done_timeout_s + settings.visit_reply_s)
        else:
            await self._listen_with_pi(st, mode, text)
        if self._superseded(st, mode):
            return
        await self._visit_ask(ASK_AGAIN_SAY if mode == "visit_identity" else OFFER_AGAIN_SAY)

    async def _listen_with_pi(self, st: SessionState, mode: str, text: str) -> None:
        st.visit_speaking = True
        try:
            await self._say_and_wait(text)
        finally:
            st.visit_speaking = False
        if self._superseded(st, mode):
            return
        st.heard.clear()
        await self._pi("listen.start", {"seconds": settings.visit_reply_s})
        await asyncio.sleep(settings.visit_reply_s)

    async def _end_visit_later(self, why: str, say: str | None, *, end_reason: str = "visit_later",
                               ai_say: str | None = None) -> None:
        """재방문을 예약하고 방문을 마친다. why는 관찰 기록에 그대로 들어간다(예: '대답이 없으셔서')."""
        st = self._require_state()
        if st.demo_visit:
            if say is not None:
                await self._temi("temi.say", {"text": ai_say or "그럼 이번 방문은 여기서 마칠게요."})
            await self._finish(SessionStatus.ABORTED, end_reason)
            return
        minutes = await self._schedule_revisit(st.resident_id, why)
        if say is not None:
            line = say.format(minutes=minutes)
            await self._temi("temi.say", {"text": f"{ai_say} {line}" if ai_say else line})
        await self._observe(st.resident_id, ObservationSource.AGENT,
                            f"찾아갔지만 {why} {minutes}분 뒤에 다시 찾아가기로 했어요.")
        await self._finish(SessionStatus.ABORTED, end_reason)

    async def _on_rfid(self, tag: str) -> None:
        st = self.state
        if st is None or not st.mode.startswith("visit_"):
            await super()._on_rfid(tag)
            return
        if st.mode != "visit_identity":
            log.info("ignored card %s during %s", tag, st.mode)
            return
        st.temi_question = None
        self._cancel_gate()
        async with SessionLocal() as db:
            card = await db.scalar(select(Resident).where(Resident.rfid_tag == tag))
        if card is not None and card.id == st.resident_id:
            self.last_card = (card.id, time.monotonic())
            await self._identified(st, "카드")
        elif card is not None:
            await self._visit_ask(WRONG_CARD_SAY.format(other=card.name, name=st.resident_name), UNCLEAR)
        else:
            await self._visit_ask(f"{UNKNOWN_CARD_SAY} {ASK_AGAIN_SAY}", UNCLEAR)

    async def _handle_speech(self, st: SessionState, text: str) -> None:
        if st.mode == "visit_moving":
            log.info("ignored speech while moving to the visit: %s", text)
            return
        if st.mode not in TALK_MODES:
            await super()._handle_speech(st, text)
            return
        if st.visit_speaking:
            log.info("ignored speech while Temi is asking: %s", text)
            return
        st.dialog.append(("어르신", text))
        if st.mode == "visit_identity":
            await self._on_identity_answer(st, text)
        else:
            await self._on_offer_answer(st, text)

    async def _on_identity_answer(self, st: SessionState, text: str) -> None:
        heard = _letters(text).casefold()
        is_a = st.resident_name.casefold() == "a"
        if is_a and A_ANSWER.fullmatch(heard):
            self._cancel_gate()
            await self._identified(st, "말")
            return
        spoken = spoken_name(st.resident_name)
        sounds = "" if spoken == _letters(st.resident_name).lower() else f"(말로 하면 '{spoken}'로 받아 적힌다)"
        decision = await self._decide(
            "visit_identity", f"{st.resident_name}님{sounds}을 찾아와 성함을 여쭈었고 '{text}'라는 말을 들었다.",
            {"confirmed": f"{st.resident_name}님 본인이라고 했다(성함을 말하거나 맞다고 함)",
             "not_resident": f"{st.resident_name}님이 아닌 다른 분이라고 했다",
             "ask_again": "어르신이 대답하셨지만 성함을 알 수 없다: 성함이나 카드를 다시 부탁한다",
             "ignore": "어르신이 로봇에게 한 말이 아니다. 잡음, 뜻없는 짧은 조각, 다른 사람 말, Temi가 한 말이 잘못 "
                       "받아 적힌 것 같은 말('저는 테니예요' 등)이면 이것을 고른다(say는 빈 문자열)"},
        )
        if self._superseded(st, "visit_identity"):
            return
        if decision is not None:
            action, say = decision.action, decision.say or None
        else:
            named = not is_a and (_letters(st.resident_name).lower() in heard or spoken in heard)
            action, say = ("confirmed" if named else "ask_again"), None
        if action == "ignore":
            return
        self._cancel_gate()
        if action == "confirmed":
            await self._identified(st, "말", say)
        elif action == "not_resident":
            await self._temi("temi.say", {"text": WRONG_PERSON_SAY.format(name=st.resident_name)})
            await self._observe(st.resident_id, ObservationSource.AGENT, f"찾아간 자리에 다른 분이 계셨어요('{text}').")
            await self._finish(SessionStatus.ABORTED, "visit_wrong_person")
        else:
            await self._visit_ask(say or ASK_AGAIN_SAY, UNCLEAR)

    async def _identified(self, st: SessionState, how: str, say: str | None = None) -> None:
        log.info("visit %s: resident confirmed by %s", st.session_id, how)
        st.mode, st.visit_asks = "visit_offer", 0
        await self._visit_ask(say or OFFER_SAY.format(name=st.resident_name))

    async def _on_offer_answer(self, st: SessionState, text: str) -> None:
        pain = any(w in text for w in PAIN_WORDS)
        decision = await self._decide(
            "visit_offer", f"찾아가 걷기 검사를 권했고 어르신이 '{text}'라고 답했다.",
            {"start_test": "하겠다고 했다: 걷기 검사를 시작한다(검사 자리로 함께 이동한다)",
             "later": "지금은 어렵고 나중에 하자는 뜻이다(피곤, 바쁨, 이따가): 다시 찾아오기를 예약한다. "
                      "say에는 언제 다시 오는지 쓰지 않는다(시스템이 덧붙인다)",
             "game": "걷기는 싫지만 앉아서 하는 게임은 하겠다: 앉아서 하는 게임을 시작한다",
             "decline": "오늘은 하지 않겠다고 분명히 했다: 방문을 마치고 요양사에게 알린다",
             "ask_pain": "몸이 불편하다는 뜻이다: 어디가 얼마나 아픈지 묻는다",
             "reply": "질문에 답하고 다시 권한다",
             "ignore": "어르신이 로봇에게 한 말이 아니다(say는 빈 문자열)"},
        )
        if self._superseded(st, "visit_offer"):
            return
        if decision is not None and pain and decision.action != "ask_pain":
            log.warning("AI chose %s for pain words %r, following the pain rule instead", decision.action, text)
            decision = None
        action, say = (decision.action, decision.say or None) if decision is not None else (offer_rule(text), None)
        if action == "ignore":
            return
        self._cancel_gate()
        if action == "start_test":
            st.visit_temi_asr = False
            if say:
                await self._temi("temi.say", {"text": say})
            await self._announce_session()
            st.gate = asyncio.create_task(self._go_to_course())
            st.gate.add_done_callback(_log_task_error)
        elif action == "later":
            await self._end_visit_later("나중에 하자고 하셔서", LATER_SAY, ai_say=say)
        elif action == "game":
            st.visit_temi_asr = False
            await self._announce_session()
            await self._temi("temi.say", {"text": say or GAME_SAY})
            st.step = len(WALK_PLAN)  # 걷기 없이 게임만 하는 검사
            await self._start_game(GameType.STROOP, level=1)
        elif action == "decline":
            await self._end_refused(text, say)
        elif action == "ask_pain":
            await self._announce_session()
            st.mode = "pain_check"
            await self._temi("temi.ask", {"text": say or PAIN_ASK})
            if not st.visit_temi_asr:
                await self._pi("listen.start", {"seconds": PAIN_LISTEN_S})
        else:
            await self._visit_ask(say or OFFER_AGAIN_SAY, UNCLEAR)
