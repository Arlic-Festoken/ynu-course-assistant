"""Preflight checks, rate limiting, SSE event bus, and session management."""

from __future__ import annotations

from ynu_course_assistant.engine.notifier import (
    AppEvent,
    EventBus,
    EventSubscription,
    Notifier,
)
from ynu_course_assistant.engine.preflight import PreflightReport, run_preflight
from ynu_course_assistant.engine.rate_limiter import Priority, RateLimiter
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
    "EventBus",
    "EventSubscription",
    "Notifier",
    "PreflightReport",
    "Priority",
    "RateLimiter",
    "SessionManager",
    "SessionNotActiveError",
    "SessionSnapshot",
    "SessionState",
    "run_preflight",
]
