"""Preflight checks, rate limiting, SSE event bus, session management, and course monitor."""

from __future__ import annotations

from ynu_course_assistant.engine.monitor import (
    WINDOW_CLOSED_KEYWORDS,
    WINDOW_NOT_OPEN_KEYWORDS,
    CourseMonitor,
    MonitorSnapshot,
    MonitorStartError,
    MonitorState,
    parse_batch_datetime,
)
from ynu_course_assistant.engine.notifier import (
    AppEvent,
    EventBus,
    EventSubscription,
    Notifier,
    TooManySubscribersError,
)
from ynu_course_assistant.engine.preflight import PreflightReport, run_preflight
from ynu_course_assistant.engine.rate_limiter import (
    Priority,
    RateLimiter,
    SafetyLevel,
    SafetyTelemetry,
)
from ynu_course_assistant.engine.session_manager import (
    BatchNotFoundError,
    ChallengeInvalidError,
    SessionManager,
    SessionNotActiveError,
    SessionSnapshot,
    SessionState,
)

__all__ = [
    "AppEvent",
    "BatchNotFoundError",
    "ChallengeInvalidError",
    "CourseMonitor",
    "EventBus",
    "EventSubscription",
    "MonitorSnapshot",
    "MonitorStartError",
    "MonitorState",
    "Notifier",
    "PreflightReport",
    "Priority",
    "RateLimiter",
    "SafetyLevel",
    "SafetyTelemetry",
    "SessionManager",
    "SessionNotActiveError",
    "SessionSnapshot",
    "SessionState",
    "TooManySubscribersError",
    "WINDOW_CLOSED_KEYWORDS",
    "WINDOW_NOT_OPEN_KEYWORDS",
    "parse_batch_datetime",
    "run_preflight",
]
