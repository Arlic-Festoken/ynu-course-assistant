from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta, timezone
from enum import Enum, StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict

from ynu_course_assistant.config import AppConfig
from ynu_course_assistant.engine.notifier import EventBus
from ynu_course_assistant.engine.rate_limiter import RateLimiter, SafetyTelemetry
from ynu_course_assistant.engine.session_manager import (
    SessionManager,
    SessionNotActiveError,
    SessionSnapshot,
    SessionState,
)
from ynu_course_assistant.protocol import (
    AuthExpiredSignal,
    CourseClass,
    CourseSearchPage,
    CourseType,
    RateLimitSignal,
    SelectedCourse,
    UpstreamHttpError,
    YnuApiClient,
    YnuProtocolError,
)
from ynu_course_assistant.storage.db import StateDB, WatchItemRecord, WatchStatus

logger = logging.getLogger(__name__)

DEFAULT_QUERY_PAGE_SIZE: int = 500

TRANSIENT_REJECTION_KEYWORDS: tuple[str, ...] = (
    "已满",
    "已选满",
    "已选完",
    "名额不足",
    "容量已满",
    "人数已满",
)

WINDOW_NOT_OPEN_KEYWORDS: tuple[str, ...] = (
    "未到选课时间",
    "不在选课时间",
    "选课尚未开始",
    "选课未开始",
    "尚未开放",
    "未开放选课",
    "非选课时间",
)

WINDOW_CLOSED_KEYWORDS: tuple[str, ...] = (
    "选课已结束",
    "选课时间已过",
    "已过选课时间",
    "选课已关闭",
    "非选课阶段",
)

PERMANENT_REJECTION_KEYWORDS: tuple[str, ...] = (
    "学分",
    "冲突",
    "先修",
    "重复选课",
    "已选",
    "不满足",
    "非本专业",
    "年级",
    "限制",
    "禁选",
)

_NEGATIVE_SUCCESS_PHRASES: tuple[str, ...] = (
    "未成功",
    "不成功",
)

_SHANGHAI_TZ = timezone(timedelta(hours=8))
_WINDOW_NOT_OPEN_BACKOFF_SEC: float = 45.0
_WINDOW_SLEEP_CHUNK_SEC: float = 30.0

_IDLE_REASON_ALL_DONE = "所有目标课程已处理完成"
_PAUSE_REASON_AUTH_EXPIRED = "登录会话已过期，请重新输入验证码登录"
_PAUSE_REASON_RATE_LIMITED = (
    "教务系统返回限流/拒访，已自动暂停保护账号，请稍后手动恢复或调大轮询间隔"
)
_PAUSE_REASON_SERVER_ERROR = (
    "教务系统持续异常超过最大自动重连次数，已自动暂停，待网站恢复后点击恢复监控"
)
_PAUSE_REASON_WINDOW_CLOSED = "当前轮次选课时间已结束，监控已自动暂停"
_GHOST_SEAT_MESSAGE = "提交后核实未出现在已选列表，继续监控"


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def parse_batch_datetime(raw: str | None) -> datetime | None:
    """Parse YNU batch begin/end timestamps (ISO8601 or Asia/Shanghai local) to UTC."""
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = f"{cleaned[:-1]}+00:00"
    parsed: datetime | None = None
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        for fmt in (
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%Y/%m/%d %H:%M:%S",
            "%Y/%m/%d %H:%M",
        ):
            try:
                parsed = datetime.strptime(cleaned, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_SHANGHAI_TZ)
    return parsed.astimezone(UTC)


def _is_tentative_success(code: str, msg: str) -> bool:
    if code == "1":
        return True
    return "成功" in msg and not any(neg in msg for neg in _NEGATIVE_SUCCESS_PHRASES)


def _is_transient_full_rejection(msg: str) -> bool:
    return any(keyword in msg for keyword in TRANSIENT_REJECTION_KEYWORDS)


def _is_window_not_open_message(msg: str) -> bool:
    return any(keyword in msg for keyword in WINDOW_NOT_OPEN_KEYWORDS)


def _is_window_closed_message(msg: str) -> bool:
    return any(keyword in msg for keyword in WINDOW_CLOSED_KEYWORDS)


def _is_permanent_rejection(code: str, msg: str) -> bool:
    if _is_tentative_success(code, msg):
        return False
    if _is_transient_full_rejection(msg):
        return False
    if _is_window_not_open_message(msg) or _is_window_closed_message(msg):
        return False
    return any(keyword in msg for keyword in PERMANENT_REJECTION_KEYWORDS)


class MonitorState(StrEnum):
    """Lifecycle state of the serialized course availability monitor."""

    IDLE = "IDLE"
    RUNNING = "RUNNING"
    WAITING_WINDOW = "WAITING_WINDOW"
    WAITING_UPSTREAM = "WAITING_UPSTREAM"
    PAUSED_AUTH_EXPIRED = "PAUSED_AUTH_EXPIRED"
    PAUSED_RATE_LIMITED = "PAUSED_RATE_LIMITED"
    PAUSED_MANUAL = "PAUSED_MANUAL"


_ACTIVE_LOOP_STATES: frozenset[MonitorState] = frozenset(
    {
        MonitorState.RUNNING,
        MonitorState.WAITING_WINDOW,
        MonitorState.WAITING_UPSTREAM,
    }
)


class MonitorStartError(Exception):
    """Raised when monitor start/resume preconditions are not met."""


class MonitorSnapshot(BaseModel):
    """Secret-free public snapshot of course monitor state."""

    model_config = ConfigDict(extra="forbid")

    state: MonitorState
    pause_reason: str
    active_watch_count: int
    confirmed_count: int
    cycles_completed: int
    next_poll_in_sec: float | None
    next_poll_at: str | None = None
    backoff_until: str | None
    window_opens_at: str | None = None
    upstream_error_streak: int = 0
    safety: SafetyTelemetry | None = None


class _CycleOutcome(Enum):
    COMPLETED = "COMPLETED"
    BACKED_OFF = "BACKED_OFF"
    STOPPED = "STOPPED"


class CourseMonitor:
    """Serialized, polite course monitor with verify-after-select and conflict retirement."""

    def __init__(
        self,
        config: AppConfig,
        db: StateDB,
        client: YnuApiClient,
        session_manager: SessionManager,
        rate_limiter: RateLimiter,
        event_bus: EventBus,
        *,
        verify_max_attempts: int = 3,
        verify_interval_sec: float = 1.5,
        max_query_pages: int = 3,
        sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        utc_now: Callable[[], datetime] | None = None,
    ) -> None:
        if verify_max_attempts < 1:
            raise ValueError(f"verify_max_attempts must be >= 1, got {verify_max_attempts}")
        if not math.isfinite(verify_interval_sec) or verify_interval_sec < 0.0:
            raise ValueError(
                f"verify_interval_sec must be finite and >= 0, got {verify_interval_sec}"
            )
        if max_query_pages < 1:
            raise ValueError(f"max_query_pages must be >= 1, got {max_query_pages}")

        self._config = config
        self._db = db
        self._client = client
        self._session_manager = session_manager
        self._rate_limiter = rate_limiter
        self._event_bus = event_bus
        self._verify_max_attempts = verify_max_attempts
        self._verify_interval_sec = verify_interval_sec
        self._max_query_pages = max_query_pages
        self._sleeper = sleeper
        self._clock = clock
        self._utc_now = utc_now or (lambda: datetime.now(UTC))

        self._state: MonitorState = MonitorState.IDLE
        self._pause_reason: str = ""
        self._cycles_completed: int = 0
        self._next_poll_deadline: float | None = None
        self._next_poll_at: str | None = None
        self._backoff_until: str | None = None
        self._window_target_utc: datetime | None = None
        self._window_opens_at: str | None = None

        self._cancel_event: asyncio.Event = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        self._lifecycle_lock: asyncio.Lock = asyncio.Lock()

        self._session_manager.register_on_expired(self._on_session_expired)

    def _active_batch_code(self) -> str:
        return self._session_manager.snapshot().batch_code

    def _count_batch_statuses(self, batch_code: str) -> tuple[int, int]:
        if not batch_code:
            return (0, 0)
        watching = 0
        confirmed = 0
        for item in self._db.list_watch_items():
            if item.batch_code != batch_code:
                continue
            if item.status == WatchStatus.WATCHING:
                watching += 1
            elif item.status == WatchStatus.CONFIRMED:
                confirmed += 1
        return (watching, confirmed)

    def _count_active_watching(self, batch_code: str) -> int:
        watching, _ = self._count_batch_statuses(batch_code)
        return watching

    def _validate_start_preconditions(self) -> tuple[SessionSnapshot, int]:
        session_snap = self._session_manager.snapshot()
        if session_snap.state != SessionState.ACTIVE:
            raise MonitorStartError("请先完成登录后再启动监控")
        if not session_snap.batch_code:
            raise MonitorStartError("当前没有有效的选课轮次，无法启动监控")
        active_count = self._count_active_watching(session_snap.batch_code)
        if active_count == 0:
            raise MonitorStartError("当前选课轮次下没有处于监控中的目标课程")
        return (session_snap, active_count)

    def snapshot(self) -> MonitorSnapshot:
        """Return a live secret-free snapshot of monitor state and active-batch counts."""
        active_watch_count, confirmed_count = self._count_batch_statuses(
            self._active_batch_code()
        )
        next_poll_in_sec: float | None = None
        if self._next_poll_deadline is not None:
            next_poll_in_sec = max(0.0, round(self._next_poll_deadline - self._clock(), 2))

        return MonitorSnapshot(
            state=self._state,
            pause_reason=self._pause_reason,
            active_watch_count=active_watch_count,
            confirmed_count=confirmed_count,
            cycles_completed=self._cycles_completed,
            next_poll_in_sec=next_poll_in_sec,
            next_poll_at=self._next_poll_at,
            backoff_until=self._backoff_until,
            window_opens_at=self._window_opens_at,
            upstream_error_streak=self._rate_limiter.consecutive_server_errors,
            safety=self._rate_limiter.telemetry(
                paused=self._state == MonitorState.PAUSED_RATE_LIMITED,
                recovering=self._state == MonitorState.WAITING_UPSTREAM,
            ),
        )

    def _emit_monitor_updated(self) -> None:
        self._event_bus.publish_event(
            "monitor_updated",
            self.snapshot().model_dump(mode="json"),
        )

    def _emit_watch_updated(self, item_id: int) -> None:
        record = self._db.get_watch_item(item_id)
        if record is not None:
            self._event_bus.publish_event(
                "watch_updated",
                record.model_dump(mode="json"),
            )

    def _clear_timing_fields(self) -> None:
        self._next_poll_deadline = None
        self._next_poll_at = None
        self._backoff_until = None
        self._window_target_utc = None
        self._window_opens_at = None

    def _server_now_utc(self) -> datetime:
        offset_ms = getattr(self._client, "clock_offset_ms", 0)
        return self._utc_now() + timedelta(milliseconds=int(offset_ms))

    def _resolve_window_target(
        self,
        session_snap: SessionSnapshot,
        *,
        scheduled_start_at: datetime | None,
        auto_wait_batch_open: bool,
        ignore_window_wait: bool,
    ) -> datetime | None:
        if ignore_window_wait:
            return None
        now_server = self._server_now_utc()
        if scheduled_start_at is not None:
            target = (
                scheduled_start_at.replace(tzinfo=_SHANGHAI_TZ)
                if scheduled_start_at.tzinfo is None
                else scheduled_start_at
            ).astimezone(UTC)
            if (target - now_server).total_seconds() > 1.0:
                return target
            return None

        if not auto_wait_batch_open:
            return None

        active_batch = next(
            (b for b in session_snap.available_batches if b.code == session_snap.batch_code),
            None,
        )
        if active_batch is None:
            return None
        parsed_begin = parse_batch_datetime(active_batch.begin_time)
        if parsed_begin is not None and (parsed_begin - now_server).total_seconds() > 1.0:
            return parsed_begin
        return None

    def _transition_to_idle(self, reason: str) -> None:
        already_same = self._state == MonitorState.IDLE and self._pause_reason == reason
        self._cancel_event.set()
        self._clear_timing_fields()
        self._state = MonitorState.IDLE
        self._pause_reason = reason
        if already_same:
            return
        self._db.append_log(
            level="INFO",
            event_type="monitor_idle",
            message=reason,
        )
        self._emit_monitor_updated()

    def _transition_to_paused_auth_expired(self, *, detail: str = "") -> None:
        already_paused = self._state == MonitorState.PAUSED_AUTH_EXPIRED
        self._cancel_event.set()
        self._clear_timing_fields()
        if already_paused:
            return
        self._state = MonitorState.PAUSED_AUTH_EXPIRED
        self._pause_reason = _PAUSE_REASON_AUTH_EXPIRED
        self._db.append_log(
            level="WARN",
            event_type="monitor_paused_auth_expired",
            message=_PAUSE_REASON_AUTH_EXPIRED,
            details={"detail": detail} if detail else {},
        )
        self._emit_monitor_updated()

    def _transition_to_paused_rate_limited(
        self,
        reason: str,
        *,
        event_type: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        already_paused = (
            self._state == MonitorState.PAUSED_RATE_LIMITED and self._pause_reason == reason
        )
        self._cancel_event.set()
        self._clear_timing_fields()
        self._state = MonitorState.PAUSED_RATE_LIMITED
        self._pause_reason = reason
        if already_paused:
            return
        self._db.append_log(
            level="WARN",
            event_type=event_type,
            message=reason,
            details=details or {},
        )
        self._emit_monitor_updated()

    def _transition_to_paused_manual(
        self,
        reason: str,
        *,
        event_type: str = "monitor_paused",
        level: str = "INFO",
        details: dict[str, Any] | None = None,
    ) -> None:
        already_same = self._state == MonitorState.PAUSED_MANUAL and self._pause_reason == reason
        self._cancel_event.set()
        self._clear_timing_fields()
        self._state = MonitorState.PAUSED_MANUAL
        self._pause_reason = reason
        if already_same:
            return
        self._db.append_log(
            level=level,
            event_type=event_type,
            message=reason,
            details=details or {},
        )
        self._emit_monitor_updated()

    async def _on_session_expired(self) -> None:
        """Immediately pause any active monitor loop when SessionManager confirms expiry."""
        if self._state not in _ACTIVE_LOOP_STATES:
            return
        # Never await self._loop_task here: this callback may execute inside _loop_task
        # or from the background heartbeat task. Signaling _cancel_event unblocks the loop.
        self._transition_to_paused_auth_expired(detail="session_expired_callback")

    async def _cancellable_sleep(self, seconds: float, cancel_event: asyncio.Event) -> bool:
        """Sleep for `seconds` via injected sleeper, aborting promptly when cancel_event fires."""
        if cancel_event.is_set():
            return False
        if seconds <= 0.0:
            return True

        async def _do_sleep() -> None:
            await self._sleeper(seconds)

        sleep_task: asyncio.Task[None] = asyncio.create_task(_do_sleep())
        cancel_task: asyncio.Task[bool] = asyncio.create_task(cancel_event.wait())
        try:
            done, pending = await asyncio.wait(
                (sleep_task, cancel_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if cancel_task in done and cancel_event.is_set():
                return False
            if sleep_task in done and not sleep_task.cancelled():
                sleep_task.result()
            return not cancel_event.is_set()
        except BaseException:
            for task in (sleep_task, cancel_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(sleep_task, cancel_task, return_exceptions=True)
            raise

    async def _await_existing_loop_task(self) -> None:
        task = self._loop_task
        self._loop_task = None
        if task is None or task is asyncio.current_task():
            return
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("CourseMonitor loop exited unexpectedly while stopping")

    async def start(
        self,
        *,
        scheduled_start_at: datetime | None = None,
        auto_wait_batch_open: bool = True,
        ignore_window_wait: bool = False,
    ) -> MonitorSnapshot:
        """Validate session & watch items, reset breaker, and start monitoring or window standby."""
        async with self._lifecycle_lock:
            has_live_task = self._loop_task is not None and not self._loop_task.done()
            if (
                self._state == MonitorState.RUNNING
                and has_live_task
                and scheduled_start_at is None
            ):
                self._validate_start_preconditions()
                return self.snapshot()

            if self._loop_task is not None:
                self._cancel_event.set()
                await self._await_existing_loop_task()

            # Validate synchronously after any prior loop exits to prevent TOCTOU races.
            session_snap, active_count = self._validate_start_preconditions()

            self._rate_limiter.reset_breaker()
            self._cancel_event.clear()
            self._clear_timing_fields()

            window_target = self._resolve_window_target(
                session_snap,
                scheduled_start_at=scheduled_start_at,
                auto_wait_batch_open=auto_wait_batch_open,
                ignore_window_wait=ignore_window_wait,
            )

            if window_target is not None:
                self._state = MonitorState.WAITING_WINDOW
                self._window_target_utc = window_target
                self._window_opens_at = window_target.isoformat()
                local_label = window_target.astimezone(_SHANGHAI_TZ).strftime("%m-%d %H:%M:%S")
                self._pause_reason = f"等待选课窗口开放（预计 {local_label} 自动开抢）"
                self._db.append_log(
                    level="INFO",
                    event_type="monitor_waiting_window",
                    message=self._pause_reason,
                    details={
                        "batch_code": session_snap.batch_code,
                        "active_watch_count": active_count,
                        "window_opens_at": self._window_opens_at,
                        "clock_offset_ms": getattr(self._client, "clock_offset_ms", 0),
                    },
                )
            else:
                self._state = MonitorState.RUNNING
                self._pause_reason = ""
                self._db.append_log(
                    level="INFO",
                    event_type="monitor_started",
                    message="已启动课程余量监控",
                    details={
                        "batch_code": session_snap.batch_code,
                        "active_watch_count": active_count,
                    },
                )

            self._loop_task = asyncio.create_task(
                self._monitor_loop(),
                name="ynu-course-monitor",
            )
            self._emit_monitor_updated()
            return self.snapshot()

    async def pause(self, reason: str = "手动暂停") -> MonitorSnapshot:
        """Stop the background loop cleanly and transition non-IDLE states to PAUSED_MANUAL."""
        async with self._lifecycle_lock:
            self._cancel_event.set()
            await self._await_existing_loop_task()
            self._clear_timing_fields()

            if self._state != MonitorState.IDLE:
                self._state = MonitorState.PAUSED_MANUAL
                self._pause_reason = reason
                self._db.append_log(
                    level="INFO",
                    event_type="monitor_paused",
                    message=reason,
                )
                self._emit_monitor_updated()
            return self.snapshot()

    async def resume(self) -> MonitorSnapshot:
        """Resume monitoring by re-validating preconditions and restarting via start()."""
        return await self.start()

    async def shutdown(self) -> None:
        """Signal cancellation and await background loop exit cleanly without raising."""
        async with self._lifecycle_lock:
            self._cancel_event.set()
            await self._await_existing_loop_task()
            self._clear_timing_fields()
            if self._state in _ACTIVE_LOOP_STATES:
                self._state = MonitorState.IDLE
                self._pause_reason = ""

    def _record_upstream_healthy(self) -> None:
        if self._cancel_event.is_set():
            return
        was_recovering = self._state == MonitorState.WAITING_UPSTREAM
        prior_errors = self._rate_limiter.consecutive_server_errors
        self._rate_limiter.record_success()
        self._session_manager.mark_activity()
        if was_recovering:
            self._state = MonitorState.RUNNING
            self._pause_reason = ""
            self._backoff_until = None
            self._db.append_log(
                level="INFO",
                event_type="upstream_recovered",
                message="教务系统已恢复正常响应，已自动切回正常监控节奏",
                details={"prior_consecutive_errors": prior_errors},
            )
            self._event_bus.publish_event(
                "upstream_recovered",
                {"prior_consecutive_errors": prior_errors},
            )
            self._emit_monitor_updated()

    async def _paced_query_courses(
        self,
        *,
        student_code: str,
        campus: str,
        batch_code: str,
        course_type: CourseType,
        query_content: str,
        page_number: int,
        page_size: int,
    ) -> CourseSearchPage:
        await self._rate_limiter.acquire("monitor", cancel_event=self._cancel_event)
        creds = self._session_manager.get_auth_context()
        page = await self._client.query_courses(
            creds,
            student_code=student_code,
            campus=campus,
            batch_code=batch_code,
            course_type=course_type,
            query_content=query_content,
            page_number=page_number,
            page_size=page_size,
        )
        self._record_upstream_healthy()
        return page

    async def _paced_submit_selection(
        self,
        *,
        student_code: str,
        campus: str,
        batch_code: str,
        teaching_class_id: str,
        course_type: CourseType,
    ) -> tuple[str, str]:
        await self._rate_limiter.acquire("monitor", cancel_event=self._cancel_event)
        creds = self._session_manager.get_auth_context()
        result = await self._client.submit_selection(
            creds,
            student_code=student_code,
            campus=campus,
            batch_code=batch_code,
            teaching_class_id=teaching_class_id,
            course_type=course_type,
        )
        self._record_upstream_healthy()
        return result

    async def _paced_list_selected_courses(
        self,
        *,
        student_code: str,
        batch_code: str,
    ) -> list[SelectedCourse]:
        await self._rate_limiter.acquire("monitor", cancel_event=self._cancel_event)
        creds = self._session_manager.get_auth_context()
        selected = await self._client.list_selected_courses(
            creds,
            student_code=student_code,
            batch_code=batch_code,
        )
        self._record_upstream_healthy()
        return selected

    async def _sleep_backoff(self, backoff_sec: float) -> _CycleOutcome:
        if self._cancel_event.is_set():
            return _CycleOutcome.STOPPED
        until_iso = (datetime.now(UTC) + timedelta(seconds=backoff_sec)).isoformat()
        self._backoff_until = until_iso
        self._next_poll_at = until_iso
        self._next_poll_deadline = self._clock() + backoff_sec
        self._emit_monitor_updated()
        try:
            slept = await self._cancellable_sleep(backoff_sec, self._cancel_event)
        finally:
            self._backoff_until = None
            self._next_poll_at = None
            self._next_poll_deadline = None

        if not slept or self._cancel_event.is_set():
            return _CycleOutcome.STOPPED
        self._emit_monitor_updated()
        return _CycleOutcome.BACKED_OFF

    def _handle_session_not_active(self) -> _CycleOutcome:
        if self._cancel_event.is_set():
            return _CycleOutcome.STOPPED
        session_state = self._session_manager.snapshot().state
        if session_state == SessionState.EXPIRED:
            self._transition_to_paused_auth_expired(detail="session_not_active_expired")
        else:
            self._transition_to_idle("会话已退出登录，监控已停止")
        return _CycleOutcome.STOPPED

    async def _handle_auth_expired(self, exc: AuthExpiredSignal) -> _CycleOutcome:
        if self._cancel_event.is_set():
            return _CycleOutcome.STOPPED
        confirmed = await self._session_manager.handle_possible_expiry(exc.generation)
        if confirmed:
            self._transition_to_paused_auth_expired(detail=exc.detail)
            return _CycleOutcome.STOPPED
        if self._cancel_event.is_set():
            return _CycleOutcome.STOPPED
        self._db.append_log(
            level="WARN",
            event_type="auth_expiry_unconfirmed",
            message="收到未确认的登录失效信号（可能为瞬时波动或旧会话），继续监控",
            details={"generation": exc.generation, "detail": exc.detail},
        )
        return _CycleOutcome.COMPLETED

    async def _handle_rate_limit(self, exc: RateLimitSignal) -> _CycleOutcome:
        if self._cancel_event.is_set():
            return _CycleOutcome.STOPPED
        should_pause, backoff_sec = self._rate_limiter.record_rate_limit(
            retry_after_sec=exc.retry_after_sec,
        )
        details: dict[str, Any] = {
            "status_code": exc.status_code,
            "detail": exc.detail,
            "consecutive_rate_limits": self._rate_limiter.consecutive_rate_limits,
            "backoff_sec": backoff_sec,
        }
        if should_pause:
            self._transition_to_paused_rate_limited(
                _PAUSE_REASON_RATE_LIMITED,
                event_type="monitor_paused_rate_limited",
                details=details,
            )
            return _CycleOutcome.STOPPED

        self._db.append_log(
            level="WARN",
            event_type="rate_limited",
            message=f"教务系统返回限流/拒访（HTTP {exc.status_code}），退避 {backoff_sec:.0f} 秒",
            details=details,
        )
        return await self._sleep_backoff(backoff_sec)

    async def _handle_server_error(self, exc: YnuProtocolError) -> _CycleOutcome:
        if self._cancel_event.is_set():
            return _CycleOutcome.STOPPED
        err_text = str(exc)
        if _is_window_closed_message(err_text):
            self._transition_to_paused_manual(
                _PAUSE_REASON_WINDOW_CLOSED,
                event_type="window_closed",
                level="WARN",
                details={"detail": err_text},
            )
            return _CycleOutcome.STOPPED
        if _is_window_not_open_message(err_text):
            self._db.append_log(
                level="WARN",
                event_type="window_not_open",
                message=f"选课窗口暂未开放，{_WINDOW_NOT_OPEN_BACKOFF_SEC:.0f} 秒后再次低频检查",
                details={"detail": err_text},
            )
            return await self._sleep_backoff(_WINDOW_NOT_OPEN_BACKOFF_SEC)

        should_pause, backoff_sec = self._rate_limiter.record_server_error()
        status_code = exc.status_code if isinstance(exc, UpstreamHttpError) else None
        streak = self._rate_limiter.consecutive_server_errors
        details: dict[str, Any] = {
            "error_type": type(exc).__name__,
            "status_code": status_code,
            "detail": err_text,
            "consecutive_server_errors": streak,
            "backoff_sec": backoff_sec,
        }
        if should_pause:
            self._transition_to_paused_rate_limited(
                _PAUSE_REASON_SERVER_ERROR,
                event_type="monitor_paused_server_error",
                details=details,
            )
            return _CycleOutcome.STOPPED

        if backoff_sec > 0.0:
            self._state = MonitorState.WAITING_UPSTREAM
            self._pause_reason = (
                f"教务系统波动/崩溃（连续 {streak} 次），{backoff_sec:.0f} 秒后低频自动重连"
            )
            self._db.append_log(
                level="WARN",
                event_type="upstream_outage_recovering",
                message=self._pause_reason,
                details=details,
            )
            return await self._sleep_backoff(backoff_sec)

        self._db.append_log(
            level="WARN",
            event_type="upstream_server_error",
            message=f"教务系统请求异常（{type(exc).__name__}），稍后重试",
            details=details,
        )
        return _CycleOutcome.COMPLETED

    async def _handle_upstream_error(
        self,
        exc: SessionNotActiveError | YnuProtocolError,
    ) -> _CycleOutcome:
        if self._cancel_event.is_set():
            return _CycleOutcome.STOPPED
        if isinstance(exc, SessionNotActiveError):
            return self._handle_session_not_active()
        if isinstance(exc, AuthExpiredSignal):
            return await self._handle_auth_expired(exc)
        if isinstance(exc, RateLimitSignal):
            return await self._handle_rate_limit(exc)
        return await self._handle_server_error(exc)

    def _check_all_done(self, *, fallback_batch_code: str) -> _CycleOutcome:
        if self._cancel_event.is_set():
            return _CycleOutcome.STOPPED
        session_snap = self._session_manager.snapshot()
        if session_snap.state != SessionState.ACTIVE:
            return self._handle_session_not_active()
        current_batch = session_snap.batch_code or fallback_batch_code
        if self._count_active_watching(current_batch) == 0:
            self._cycles_completed += 1
            self._transition_to_idle(_IDLE_REASON_ALL_DONE)
            return _CycleOutcome.STOPPED
        return _CycleOutcome.COMPLETED

    async def _verify_enrolled(
        self,
        teaching_class_id: str,
        *,
        student_code: str,
        batch_code: str,
    ) -> bool:
        """Authoritatively verify enrollment via courseResult.do with bounded retries."""
        for attempt in range(1, self._verify_max_attempts + 1):
            if self._cancel_event.is_set():
                raise asyncio.CancelledError("Verification cancelled")

            selected = await self._paced_list_selected_courses(
                student_code=student_code,
                batch_code=batch_code,
            )
            if any(c.teaching_class_id == teaching_class_id for c in selected):
                return True

            if attempt < self._verify_max_attempts:
                slept = await self._cancellable_sleep(
                    self._verify_interval_sec,
                    self._cancel_event,
                )
                if not slept:
                    raise asyncio.CancelledError("Verification sleep cancelled")
        return False

    def _confirm_item(
        self,
        *,
        item: WatchItemRecord,
        course: CourseClass,
        active_batch_code: str,
        retired_item_ids: set[int],
    ) -> _CycleOutcome:
        confirmed_at = _utc_now_iso()
        self._db.update_watch_status(
            item.id,
            WatchStatus.CONFIRMED,
            message="选课已核实成功",
            remain=course.remain,
            capacity=course.capacity,
            confirmed_at=confirmed_at,
        )
        self._db.append_log(
            level="INFO",
            event_type="course_confirmed",
            message=f"课程选课核实成功：{item.course_name} ({item.teaching_class_id})",
            teaching_class_id=item.teaching_class_id,
            details={
                "watch_item_id": item.id,
                "course_name": item.course_name,
                "teacher_name": item.teacher_name,
                "batch_code": item.batch_code,
                "confirmed_at": confirmed_at,
            },
        )

        confirmed_record = self._db.get_watch_item(item.id)
        payload = (
            confirmed_record.model_dump(mode="json")
            if confirmed_record is not None
            else {
                "id": item.id,
                "batch_code": item.batch_code,
                "teaching_class_id": item.teaching_class_id,
                "course_name": item.course_name,
                "teacher_name": item.teacher_name,
                "status": WatchStatus.CONFIRMED.value,
                "confirmed_at": confirmed_at,
            }
        )
        self._event_bus.publish_event("course_confirmed", payload)
        self._event_bus.publish_event("watch_updated", payload)

        group_id = (item.conflict_group_id or "").strip()
        if group_id:
            retired_ids = self._db.retire_conflict_group(group_id, winner_item_id=item.id)
            for retired_id in retired_ids:
                retired_item_ids.add(retired_id)
                retired_record = self._db.get_watch_item(retired_id)
                retired_tc_id = (
                    retired_record.teaching_class_id if retired_record is not None else None
                )
                retired_name = (
                    retired_record.course_name if retired_record is not None else str(retired_id)
                )
                self._db.append_log(
                    level="INFO",
                    event_type="conflict_group_retired",
                    message=(
                        f"同冲突组课程已自动停用：{retired_name}"
                        f"（由 {item.course_name} 确认触发）"
                    ),
                    teaching_class_id=retired_tc_id,
                    details={
                        "conflict_group_id": group_id,
                        "winner_item_id": item.id,
                        "winner_teaching_class_id": item.teaching_class_id,
                        "retired_item_id": retired_id,
                    },
                )
                if retired_record is not None:
                    self._event_bus.publish_event(
                        "watch_updated",
                        retired_record.model_dump(mode="json"),
                    )

        return self._check_all_done(fallback_batch_code=active_batch_code)

    def _record_ghost_seat(self, *, item: WatchItemRecord, course: CourseClass) -> None:
        self._db.update_watch_status(
            item.id,
            WatchStatus.WATCHING,
            message=_GHOST_SEAT_MESSAGE,
            remain=course.remain,
            capacity=course.capacity,
        )
        self._db.append_log(
            level="WARN",
            event_type="ghost_seat",
            message=_GHOST_SEAT_MESSAGE,
            teaching_class_id=item.teaching_class_id,
            details={
                "watch_item_id": item.id,
                "course_name": item.course_name,
                "verify_attempts": self._verify_max_attempts,
            },
        )
        self._emit_watch_updated(item.id)

    async def _attempt_select_and_verify(
        self,
        *,
        item: WatchItemRecord,
        course: CourseClass,
        course_type: CourseType,
        student_code: str,
        campus: str,
        active_batch_code: str,
        retired_item_ids: set[int],
    ) -> _CycleOutcome:
        uncertain_post = False
        code = ""
        msg = ""

        try:
            code, msg = await self._paced_submit_selection(
                student_code=student_code,
                campus=campus,
                batch_code=active_batch_code,
                teaching_class_id=item.teaching_class_id,
                course_type=course_type,
            )
        except UpstreamHttpError as exc:
            if self._cancel_event.is_set():
                return _CycleOutcome.STOPPED
            if exc.status_code is None:
                # Uncertain network timeout/transport error after POST: verify via courseResult.do
                uncertain_post = True
                self._db.append_log(
                    level="WARN",
                    event_type="select_uncertain_error",
                    message="选课提交后网络异常/超时，正在核实已选课程列表",
                    teaching_class_id=item.teaching_class_id,
                    details={"watch_item_id": item.id, "detail": exc.detail},
                )
            else:
                return await self._handle_upstream_error(exc)
        except (SessionNotActiveError, YnuProtocolError) as exc:
            return await self._handle_upstream_error(exc)

        if self._cancel_event.is_set():
            return _CycleOutcome.STOPPED

        if uncertain_post or _is_tentative_success(code, msg):
            try:
                enrolled = await self._verify_enrolled(
                    item.teaching_class_id,
                    student_code=student_code,
                    batch_code=active_batch_code,
                )
            except (SessionNotActiveError, YnuProtocolError) as exc:
                return await self._handle_upstream_error(exc)

            if self._cancel_event.is_set():
                return _CycleOutcome.STOPPED

            if enrolled:
                return self._confirm_item(
                    item=item,
                    course=course,
                    active_batch_code=active_batch_code,
                    retired_item_ids=retired_item_ids,
                )

            self._record_ghost_seat(item=item, course=course)
            return _CycleOutcome.COMPLETED

        if _is_permanent_rejection(code, msg):
            try:
                selected = await self._paced_list_selected_courses(
                    student_code=student_code,
                    batch_code=active_batch_code,
                )
            except (SessionNotActiveError, YnuProtocolError) as exc:
                return await self._handle_upstream_error(exc)

            if self._cancel_event.is_set():
                return _CycleOutcome.STOPPED

            if any(c.teaching_class_id == item.teaching_class_id for c in selected):
                return self._confirm_item(
                    item=item,
                    course=course,
                    active_batch_code=active_batch_code,
                    retired_item_ids=retired_item_ids,
                )

            self._db.update_watch_status(
                item.id,
                WatchStatus.BLOCKED,
                message=msg,
                remain=course.remain,
                capacity=course.capacity,
            )
            self._db.append_log(
                level="WARN",
                event_type="course_blocked",
                message=f"选课被教务系统拒绝：{msg}",
                teaching_class_id=item.teaching_class_id,
                details={
                    "watch_item_id": item.id,
                    "course_name": item.course_name,
                    "code": code,
                    "msg": msg,
                },
            )
            self._emit_watch_updated(item.id)
            return self._check_all_done(fallback_batch_code=active_batch_code)

        if _is_window_closed_message(msg):
            self._db.update_watch_status(
                item.id,
                WatchStatus.WATCHING,
                message=msg,
                remain=course.remain,
                capacity=course.capacity,
            )
            self._emit_watch_updated(item.id)
            self._transition_to_paused_manual(
                _PAUSE_REASON_WINDOW_CLOSED,
                event_type="window_closed",
                level="WARN",
                details={
                    "watch_item_id": item.id,
                    "teaching_class_id": item.teaching_class_id,
                    "msg": msg,
                },
            )
            return _CycleOutcome.STOPPED

        if _is_window_not_open_message(msg):
            wait_msg = f"{msg}（低频守候中）"
            self._db.update_watch_status(
                item.id,
                WatchStatus.WATCHING,
                message=wait_msg,
                remain=course.remain,
                capacity=course.capacity,
            )
            self._db.append_log(
                level="WARN",
                event_type="window_not_open",
                message=f"选课窗口尚未开放：{msg}，{_WINDOW_NOT_OPEN_BACKOFF_SEC:.0f} 秒后重试",
                teaching_class_id=item.teaching_class_id,
                details={"watch_item_id": item.id, "msg": msg},
            )
            self._emit_watch_updated(item.id)
            return await self._sleep_backoff(_WINDOW_NOT_OPEN_BACKOFF_SEC)

        # Transient full / busy rejection: log INFO and keep WATCHING for next cycle.
        transient_msg = msg or "名额已满"
        prev_msg = item.last_message
        self._db.update_watch_status(
            item.id,
            WatchStatus.WATCHING,
            message=transient_msg,
            remain=course.remain,
            capacity=course.capacity,
        )
        self._db.append_log(
            level="INFO",
            event_type="select_transient_rejected",
            message=f"选课暂未成功（继续监控）：{transient_msg}",
            teaching_class_id=item.teaching_class_id,
            details={
                "watch_item_id": item.id,
                "course_name": item.course_name,
                "code": code,
                "msg": transient_msg,
            },
        )
        if prev_msg != transient_msg:
            self._emit_watch_updated(item.id)
        return _CycleOutcome.COMPLETED

    async def run_one_cycle(self) -> None:
        """Execute a single serialized monitoring cycle (public for deterministic testing)."""
        if self._loop_task is None or self._loop_task.done():
            self._cancel_event.clear()
        await self._run_one_cycle_internal()

    async def _run_one_cycle_internal(self) -> _CycleOutcome:
        if self._cancel_event.is_set():
            return _CycleOutcome.STOPPED

        session_snap = self._session_manager.snapshot()
        if session_snap.state != SessionState.ACTIVE or not session_snap.batch_code:
            return self._handle_session_not_active()

        active_batch_code = session_snap.batch_code
        student_code = session_snap.student_code
        campus = session_snap.campus or "02"

        active_items = [
            item
            for item in self._db.list_watch_items()
            if item.status == WatchStatus.WATCHING and item.batch_code == active_batch_code
        ]
        if not active_items:
            self._transition_to_idle(_IDLE_REASON_ALL_DONE)
            return _CycleOutcome.STOPPED

        groups: dict[tuple[str, str], list[WatchItemRecord]] = {}
        for item in active_items:
            query_key = (item.course_number or "").strip() or item.course_name.strip()
            raw_type = item.course_type_code.strip()
            try:
                resolved_type = CourseType.from_any(raw_type).code
            except ValueError:
                resolved_type = raw_type
            groups.setdefault((resolved_type, query_key), []).append(item)

        retired_item_ids: set[int] = set()

        for (course_type_code, query_key), group_items in groups.items():
            if self._cancel_event.is_set():
                return _CycleOutcome.STOPPED

            live_items: list[WatchItemRecord] = []
            for item in group_items:
                if item.id in retired_item_ids:
                    continue
                fresh = self._db.get_watch_item(item.id)
                if (
                    fresh is not None
                    and fresh.status == WatchStatus.WATCHING
                    and fresh.batch_code == active_batch_code
                ):
                    live_items.append(fresh)

            if not live_items:
                continue

            try:
                course_type = CourseType.from_any(course_type_code)
            except ValueError:
                for item in live_items:
                    err_msg = f"不支持的课程类别：{item.course_type_code}"
                    self._db.update_watch_status(item.id, WatchStatus.BLOCKED, message=err_msg)
                    self._db.append_log(
                        level="WARN",
                        event_type="course_blocked",
                        message=err_msg,
                        teaching_class_id=item.teaching_class_id,
                        details={
                            "watch_item_id": item.id,
                            "course_type_code": item.course_type_code,
                        },
                    )
                    self._emit_watch_updated(item.id)
                continue

            target_ids = {item.teaching_class_id for item in live_items}
            matched_by_tc_id: dict[str, CourseClass] = {}
            fetched_count = 0
            group_query_failed = False

            for page_num in range(self._max_query_pages):
                if self._cancel_event.is_set():
                    return _CycleOutcome.STOPPED

                try:
                    page = await self._paced_query_courses(
                        student_code=student_code,
                        campus=campus,
                        batch_code=active_batch_code,
                        course_type=course_type,
                        query_content=query_key,
                        page_number=page_num,
                        page_size=DEFAULT_QUERY_PAGE_SIZE,
                    )
                except (SessionNotActiveError, YnuProtocolError) as exc:
                    outcome = await self._handle_upstream_error(exc)
                    if outcome != _CycleOutcome.COMPLETED:
                        return outcome
                    group_query_failed = True
                    break

                if self._cancel_event.is_set():
                    return _CycleOutcome.STOPPED

                for course in page.items:
                    if course.teaching_class_id in target_ids:
                        matched_by_tc_id[course.teaching_class_id] = course

                page_row_count = (
                    page.raw_row_count if page.raw_row_count is not None else len(page.items)
                )
                fetched_count += page_row_count
                if target_ids.issubset(matched_by_tc_id.keys()):
                    break
                if not page.items or page_row_count <= 0:
                    break
                if fetched_count >= page.total_count:
                    break

            if group_query_failed:
                continue

            for item in live_items:
                if self._cancel_event.is_set():
                    return _CycleOutcome.STOPPED
                if item.id in retired_item_ids:
                    continue

                fresh = self._db.get_watch_item(item.id)
                if (
                    fresh is None
                    or fresh.status != WatchStatus.WATCHING
                    or fresh.batch_code != active_batch_code
                ):
                    continue

                matched_course = matched_by_tc_id.get(fresh.teaching_class_id)
                if matched_course is None:
                    missing_msg = "本轮未在选课列表查到该教学班，继续监控"
                    changed_missing = fresh.last_message != missing_msg
                    self._db.update_watch_status(
                        fresh.id,
                        WatchStatus.WATCHING,
                        message=missing_msg,
                        remain=fresh.last_remain,
                        capacity=fresh.last_capacity,
                    )
                    if changed_missing:
                        self._db.append_log(
                            level="WARN",
                            event_type="course_not_found_in_query",
                            message=(
                                f"本轮查询未匹配到目标教学班：{fresh.course_name} "
                                f"({fresh.teaching_class_id})"
                            ),
                            teaching_class_id=fresh.teaching_class_id,
                            details={"watch_item_id": fresh.id, "query_key": query_key},
                        )
                        self._emit_watch_updated(fresh.id)
                    continue

                seat_changed = (
                    fresh.last_remain != matched_course.remain
                    or fresh.last_capacity != matched_course.capacity
                )
                self._db.update_watch_status(
                    fresh.id,
                    WatchStatus.WATCHING,
                    message=fresh.last_message,
                    remain=matched_course.remain,
                    capacity=matched_course.capacity,
                )
                if seat_changed:
                    self._emit_watch_updated(fresh.id)

                if not (matched_course.remain > 0 and not matched_course.is_full):
                    continue

                step_outcome = await self._attempt_select_and_verify(
                    item=fresh,
                    course=matched_course,
                    course_type=course_type,
                    student_code=student_code,
                    campus=campus,
                    active_batch_code=active_batch_code,
                    retired_item_ids=retired_item_ids,
                )
                if step_outcome != _CycleOutcome.COMPLETED:
                    return step_outcome

        if self._cancel_event.is_set():
            return _CycleOutcome.STOPPED

        end_session_snap = self._session_manager.snapshot()
        if end_session_snap.state != SessionState.ACTIVE:
            return self._handle_session_not_active()

        self._cycles_completed += 1
        current_batch = end_session_snap.batch_code or active_batch_code
        if self._count_active_watching(current_batch) == 0:
            self._transition_to_idle(_IDLE_REASON_ALL_DONE)
            return _CycleOutcome.STOPPED
        return _CycleOutcome.COMPLETED

    async def _wait_for_window_open(self) -> bool:
        """Sleep politely without issuing course queries until server clock reaches window start."""
        while (
            not self._cancel_event.is_set()
            and self._state == MonitorState.WAITING_WINDOW
            and self._window_target_utc is not None
        ):
            remaining = (self._window_target_utc - self._server_now_utc()).total_seconds()
            if remaining <= 0.0:
                break
            chunk = min(remaining, _WINDOW_SLEEP_CHUNK_SEC)
            slept = await self._cancellable_sleep(chunk, self._cancel_event)
            if not slept:
                return False

        if self._cancel_event.is_set() or self._state != MonitorState.WAITING_WINDOW:
            return False

        self._window_target_utc = None
        self._window_opens_at = None
        self._state = MonitorState.RUNNING
        self._pause_reason = ""
        self._db.append_log(
            level="INFO",
            event_type="window_opened",
            message="已到达选课开放时间，自动开始礼貌监控余量",
        )
        self._event_bus.publish_event("window_opened", {"state": MonitorState.RUNNING.value})
        self._emit_monitor_updated()
        return True

    async def _monitor_loop(self) -> None:
        try:
            if self._state == MonitorState.WAITING_WINDOW:
                opened = await self._wait_for_window_open()
                if not opened:
                    return

            while not self._cancel_event.is_set() and self._state in {
                MonitorState.RUNNING,
                MonitorState.WAITING_UPSTREAM,
            }:
                outcome = await self._run_one_cycle_internal()
                if (
                    outcome == _CycleOutcome.STOPPED
                    or self._cancel_event.is_set()
                    or self._state not in {MonitorState.RUNNING, MonitorState.WAITING_UPSTREAM}
                ):
                    break
                if outcome == _CycleOutcome.BACKED_OFF:
                    continue

                delay_sec = self._rate_limiter.next_cycle_delay()
                self._next_poll_deadline = self._clock() + delay_sec
                self._next_poll_at = (
                    datetime.now(UTC) + timedelta(seconds=delay_sec)
                ).isoformat()
                self._emit_monitor_updated()
                try:
                    slept = await self._cancellable_sleep(delay_sec, self._cancel_event)
                finally:
                    self._next_poll_deadline = None
                    self._next_poll_at = None
                if not slept:
                    break
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("Unhandled error in CourseMonitor background loop")
            if self._state in _ACTIVE_LOOP_STATES:
                self._state = MonitorState.PAUSED_MANUAL
                self._pause_reason = "监控循环发生未预期错误，已自动暂停"
                self._clear_timing_fields()
                try:
                    self._db.append_log(
                        level="ERROR",
                        event_type="monitor_loop_error",
                        message="监控循环发生未预期错误，已自动暂停",
                    )
                except Exception:
                    logger.exception("Failed to write monitor_loop_error audit log")
                self._emit_monitor_updated()
        finally:
            self._next_poll_deadline = None
            self._next_poll_at = None
            self._backoff_until = None


__all__ = [
    "CourseMonitor",
    "DEFAULT_QUERY_PAGE_SIZE",
    "MonitorSnapshot",
    "MonitorStartError",
    "MonitorState",
    "PERMANENT_REJECTION_KEYWORDS",
    "TRANSIENT_REJECTION_KEYWORDS",
    "WINDOW_CLOSED_KEYWORDS",
    "WINDOW_NOT_OPEN_KEYWORDS",
    "parse_batch_datetime",
]
