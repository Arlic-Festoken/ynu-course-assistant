from __future__ import annotations

import asyncio
import contextlib
import heapq
import math
import random
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict

Priority = Literal["interactive", "monitor"]
SafetyLevel = Literal["safe", "throttled", "recovering", "paused"]

MIN_POLL_INTERVAL_SEC: float = 5.0
MAX_POLL_INTERVAL_MIN_SEC: float = 120.0
MAX_POLL_INTERVAL_MAX_SEC: float = 300.0
MIN_REQUEST_GAP_FLOOR_SEC: float = 2.0
MAX_EFFECTIVE_GAP_SEC: float = 15.0
BACKOFF_STEPS_SEC: tuple[float, float, float] = (30.0, 60.0, 120.0)
SERVER_ERROR_RECOVERY_STEPS_SEC: tuple[float, ...] = (15.0, 30.0, 60.0, 90.0, 120.0)
SERVER_ERROR_MAX_OUTAGE_FAILURES: int = 30
MAX_RETRY_AFTER_CLAMP_SEC: float = 600.0
SERVER_ERROR_BACKOFF_THRESHOLD: int = 2
DEFAULT_MAX_REQUESTS_PER_MINUTE: int = 20
MIN_MAX_REQUESTS_PER_MINUTE: int = 6
MAX_MAX_REQUESTS_PER_MINUTE: int = 25
ROLLING_WINDOW_SEC: float = 60.0
_LATENCY_EWMA_ALPHA: float = 0.3
_LATENCY_SLOW_MS: float = 2000.0
_LATENCY_VERY_SLOW_MS: float = 4000.0


class SafetyTelemetry(BaseModel):
    """Live anti-ban & anti-DDoS protection telemetry exposed to the UI."""

    model_config = ConfigDict(extra="forbid")

    requests_last_minute: int
    max_requests_per_minute: int
    min_request_gap_sec: float
    effective_min_gap_sec: float
    adaptive_multiplier: float
    avg_latency_ms: float | None
    consecutive_rate_limits: int
    consecutive_server_errors: int
    safety_level: SafetyLevel

_PRIORITY_RANK: dict[str, int] = {
    "interactive": 0,
    "monitor": 1,
}


def _require_finite_float(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be a finite number, got {value!r}") from exc
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return numeric


def _validate_poll_intervals(min_sec: float, max_sec: float) -> tuple[float, float]:
    lo = _require_finite_float("poll_interval_min_sec", min_sec)
    hi = _require_finite_float("poll_interval_max_sec", max_sec)
    if not (MIN_POLL_INTERVAL_SEC <= lo <= MAX_POLL_INTERVAL_MIN_SEC):
        raise ValueError(
            f"poll_interval_min_sec must be within "
            f"[{MIN_POLL_INTERVAL_SEC}, {MAX_POLL_INTERVAL_MIN_SEC}], got {lo}"
        )
    if not (lo <= hi <= MAX_POLL_INTERVAL_MAX_SEC):
        raise ValueError(
            f"poll_interval_max_sec must be within [{lo}, {MAX_POLL_INTERVAL_MAX_SEC}], got {hi}"
        )
    return (lo, hi)


def _validate_min_request_gap(gap_sec: float) -> float:
    gap = _require_finite_float("min_request_gap_sec", gap_sec)
    if gap < MIN_REQUEST_GAP_FLOOR_SEC:
        raise ValueError(
            f"min_request_gap_sec must be >= {MIN_REQUEST_GAP_FLOOR_SEC}, got {gap}"
        )
    return gap


def _validate_max_requests_per_minute(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError(f"max_requests_per_minute must be an integer, got {limit!r}")
    if not (MIN_MAX_REQUESTS_PER_MINUTE <= limit <= MAX_MAX_REQUESTS_PER_MINUTE):
        raise ValueError(
            "max_requests_per_minute must be within "
            f"[{MIN_MAX_REQUESTS_PER_MINUTE}, {MAX_MAX_REQUESTS_PER_MINUTE}], got {limit}"
        )
    return limit


@dataclass(order=True)
class _Waiter:
    priority_rank: int
    seq: int
    future: asyncio.Future[None] = field(compare=False)
    settled: asyncio.Future[None] = field(compare=False)
    cancel_event: asyncio.Event | None = field(default=None, compare=False)
    cancelled: bool = field(default=False, compare=False)


class RateLimiter:
    """Global polite request spacer with interactive priority queue and circuit breaker."""

    def __init__(
        self,
        poll_interval_min_sec: float = 10.0,
        poll_interval_max_sec: float = 18.0,
        min_request_gap_sec: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: Callable[[float, float], float] = random.uniform,
        *,
        max_requests_per_minute: int = DEFAULT_MAX_REQUESTS_PER_MINUTE,
    ) -> None:
        lo, hi = _validate_poll_intervals(poll_interval_min_sec, poll_interval_max_sec)
        gap = _validate_min_request_gap(min_request_gap_sec)
        rpm = _validate_max_requests_per_minute(max_requests_per_minute)

        self._poll_interval_min_sec: float = lo
        self._poll_interval_max_sec: float = hi
        self._min_request_gap_sec: float = gap
        self._max_requests_per_minute: int = rpm
        self._clock: Callable[[], float] = clock
        self._sleeper: Callable[[float], Awaitable[None]] = sleeper
        self._rng: Callable[[float, float], float] = rng

        self._consecutive_rate_limits: int = 0
        self._consecutive_server_errors: int = 0
        self._latency_ewma_ms: float | None = None

        self._last_grant_at: float | None = None
        self._grant_history: deque[float] = deque()
        self._seq: int = 0
        self._waiters: list[_Waiter] = []
        self._inflight_waiter: _Waiter | None = None
        self._drain_task: asyncio.Task[None] | None = None

    @property
    def poll_interval_min_sec(self) -> float:
        return self._poll_interval_min_sec

    @property
    def poll_interval_max_sec(self) -> float:
        return self._poll_interval_max_sec

    @property
    def min_request_gap_sec(self) -> float:
        return self._min_request_gap_sec

    @property
    def consecutive_rate_limits(self) -> int:
        return self._consecutive_rate_limits

    @property
    def consecutive_server_errors(self) -> int:
        return self._consecutive_server_errors

    @property
    def max_requests_per_minute(self) -> int:
        return self._max_requests_per_minute

    @property
    def avg_latency_ms(self) -> float | None:
        if self._latency_ewma_ms is None:
            return None
        return round(self._latency_ewma_ms, 1)

    @property
    def adaptive_multiplier(self) -> float:
        """Automatic slowdown factor when upstream is slow or returning repeated errors."""
        if self._consecutive_rate_limits >= 1:
            return 2.5
        if self._consecutive_server_errors >= 3 or (
            self._latency_ewma_ms is not None and self._latency_ewma_ms > _LATENCY_VERY_SLOW_MS
        ):
            return 2.0
        if self._consecutive_server_errors >= 2 or (
            self._latency_ewma_ms is not None and self._latency_ewma_ms > _LATENCY_SLOW_MS
        ):
            return 1.5
        return 1.0

    @property
    def effective_min_gap_sec(self) -> float:
        return min(
            MAX_EFFECTIVE_GAP_SEC,
            round(self._min_request_gap_sec * self.adaptive_multiplier, 3),
        )

    def _prune_grant_history(self, now: float) -> None:
        cutoff = now - ROLLING_WINDOW_SEC
        while self._grant_history and self._grant_history[0] <= cutoff:
            self._grant_history.popleft()

    @property
    def requests_last_minute(self) -> int:
        now = self._clock()
        self._prune_grant_history(now)
        return len(self._grant_history)

    def observe_latency(self, latency_ms: float) -> None:
        """Update EWMA upstream response latency used for adaptive throttling."""
        if isinstance(latency_ms, bool) or not isinstance(latency_ms, (int, float)):
            return
        numeric = float(latency_ms)
        if not math.isfinite(numeric) or numeric < 0.0:
            return
        if self._latency_ewma_ms is None:
            self._latency_ewma_ms = numeric
        else:
            self._latency_ewma_ms = (
                _LATENCY_EWMA_ALPHA * numeric
                + (1.0 - _LATENCY_EWMA_ALPHA) * self._latency_ewma_ms
            )

    def telemetry(
        self,
        *,
        paused: bool = False,
        recovering: bool = False,
    ) -> SafetyTelemetry:
        """Return a live secret-free snapshot of rate-limit & server-protection health."""
        mult = self.adaptive_multiplier
        req_count = self.requests_last_minute
        level: SafetyLevel
        if paused:
            level = "paused"
        elif recovering:
            level = "recovering"
        elif mult > 1.0 or req_count >= int(self._max_requests_per_minute * 0.8):
            level = "throttled"
        else:
            level = "safe"
        return SafetyTelemetry(
            requests_last_minute=req_count,
            max_requests_per_minute=self._max_requests_per_minute,
            min_request_gap_sec=self._min_request_gap_sec,
            effective_min_gap_sec=self.effective_min_gap_sec,
            adaptive_multiplier=mult,
            avg_latency_ms=self.avg_latency_ms,
            consecutive_rate_limits=self._consecutive_rate_limits,
            consecutive_server_errors=self._consecutive_server_errors,
            safety_level=level,
        )

    def update_intervals(self, min_sec: float, max_sec: float) -> None:
        """Validate and update randomized polling interval bounds."""
        lo, hi = _validate_poll_intervals(min_sec, max_sec)
        self._poll_interval_min_sec = lo
        self._poll_interval_max_sec = hi

    def next_cycle_delay(self) -> float:
        """Return a randomized delay scaled by adaptive server-load throttling."""
        raw = float(self._rng(self._poll_interval_min_sec, self._poll_interval_max_sec))
        if not math.isfinite(raw):
            base = self._poll_interval_min_sec
        else:
            base = min(max(raw, self._poll_interval_min_sec), self._poll_interval_max_sec)
        scaled = base * self.adaptive_multiplier
        return min(max(scaled, self._poll_interval_min_sec), MAX_POLL_INTERVAL_MAX_SEC)

    def record_success(self) -> None:
        """Reset consecutive rate-limit and server-error counters after a healthy response."""
        self._consecutive_rate_limits = 0
        self._consecutive_server_errors = 0

    def record_rate_limit(self, retry_after_sec: float | None = None) -> tuple[bool, float]:
        """Record a 429/WAF rate-limit response and return (should_pause_circuit, backoff_sec)."""
        self._consecutive_rate_limits += 1
        step_idx = min(self._consecutive_rate_limits - 1, len(BACKOFF_STEPS_SEC) - 1)
        should_pause = self._consecutive_rate_limits >= len(BACKOFF_STEPS_SEC)
        backoff = BACKOFF_STEPS_SEC[step_idx]
        if (
            retry_after_sec is not None
            and not isinstance(retry_after_sec, bool)
            and math.isfinite(retry_after_sec)
            and retry_after_sec > 0.0
        ):
            backoff = max(backoff, min(float(retry_after_sec), MAX_RETRY_AFTER_CLAMP_SEC))
        return (should_pause, backoff)

    def record_server_error(self) -> tuple[bool, float]:
        """Record a 5xx/timeout/HTML-outage error with jittered half-open recovery backoff.

        Unlike WAF 403/429 (which hard-pauses on the 3rd hit to protect the account),
        server crashes enter low-frequency jittered auto-recovery (15 -> 30 -> 60 -> 90 -> 120s)
        so brief 3-15 minute campus outages recover automatically without stranding monitoring.
        """
        self._consecutive_server_errors += 1
        if self._consecutive_server_errors < SERVER_ERROR_BACKOFF_THRESHOLD:
            return (False, 0.0)
        offset = self._consecutive_server_errors - SERVER_ERROR_BACKOFF_THRESHOLD
        step_idx = min(offset, len(SERVER_ERROR_RECOVERY_STEPS_SEC) - 1)
        base = SERVER_ERROR_RECOVERY_STEPS_SEC[step_idx]
        raw_jittered = float(self._rng(base * 0.85, base * 1.15))
        if not math.isfinite(raw_jittered):
            backoff = base
        else:
            backoff = round(min(max(raw_jittered, base * 0.85), base * 1.15), 2)
        should_pause = self._consecutive_server_errors >= SERVER_ERROR_MAX_OUTAGE_FAILURES
        return (should_pause, backoff)

    def reset_breaker(self) -> None:
        """Manually clear both rate-limit and server-error circuit-breaker counters."""
        self._consecutive_rate_limits = 0
        self._consecutive_server_errors = 0

    def _record_grant(self, now: float) -> None:
        self._last_grant_at = now
        self._prune_grant_history(now)
        self._grant_history.append(now)

    def _remaining_gap(self) -> float:
        now = self._clock()
        self._prune_grant_history(now)
        spacing_wait = 0.0
        eff_gap = self.effective_min_gap_sec
        if self._last_grant_at is not None:
            elapsed = now - self._last_grant_at
            if elapsed < eff_gap:
                spacing_wait = max(
                    (self._last_grant_at + eff_gap) - now,
                    eff_gap - elapsed,
                )

        budget_wait = 0.0
        if len(self._grant_history) >= self._max_requests_per_minute:
            oldest = self._grant_history[0]
            budget_wait = max(0.0, (oldest + ROLLING_WINDOW_SEC) - now)
        return max(spacing_wait, budget_wait)

    @staticmethod
    def _is_waiter_dead(waiter: _Waiter) -> bool:
        return (
            waiter.cancelled
            or waiter.future.done()
            or (waiter.cancel_event is not None and waiter.cancel_event.is_set())
        )

    @staticmethod
    def _settle_waiter(waiter: _Waiter) -> None:
        if not waiter.settled.done():
            waiter.settled.set_result(None)

    def _prune_cancelled_waiters(self) -> None:
        while self._waiters and self._is_waiter_dead(self._waiters[0]):
            heapq.heappop(self._waiters)

    def _has_live_waiters(self) -> bool:
        self._prune_cancelled_waiters()
        return any(not self._is_waiter_dead(w) for w in self._waiters)

    def _has_active_work(self) -> bool:
        if self._has_live_waiters():
            return True
        return self._inflight_waiter is not None and not self._inflight_waiter.settled.done()

    def _pop_next_live_waiter(self) -> _Waiter | None:
        while self._waiters:
            waiter = heapq.heappop(self._waiters)
            if not self._is_waiter_dead(waiter):
                return waiter
        return None

    def _ensure_drain_task(self) -> None:
        if self._drain_task is None or self._drain_task.done():
            self._drain_task = asyncio.create_task(self._drain_queue())

    def _cancel_drain_if_idle_nowait(self) -> None:
        if self._has_active_work():
            return
        task = self._drain_task
        self._drain_task = None
        if task is not None and not task.done():
            task.cancel()

    async def _cancel_drain_if_idle(self) -> None:
        if self._has_active_work():
            return
        task = self._drain_task
        self._drain_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _drain_queue(self) -> None:
        try:
            while True:
                if not self._has_live_waiters():
                    return

                remaining = self._remaining_gap()
                if remaining > 0.0:
                    await self._sleeper(remaining)
                    continue

                waiter = self._pop_next_live_waiter()
                if waiter is None:
                    return

                self._inflight_waiter = waiter
                try:
                    waiter.future.set_result(None)
                    # Wait for the granted waiter to finish any cancel_task cleanup
                    # and either record _last_grant_at or abort before pacing next.
                    await waiter.settled
                finally:
                    if self._inflight_waiter is waiter:
                        self._inflight_waiter = None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            while self._waiters:
                waiter = heapq.heappop(self._waiters)
                if not self._is_waiter_dead(waiter):
                    waiter.future.set_exception(exc)
            return
        finally:
            if self._drain_task is asyncio.current_task():
                self._drain_task = None
            if self._has_live_waiters() and (
                self._drain_task is None or self._drain_task.done()
            ):
                self._drain_task = asyncio.create_task(self._drain_queue())

    @staticmethod
    async def _wait_for_slot(
        waiter: _Waiter,
        cancel_event: asyncio.Event | None,
    ) -> None:
        if cancel_event is None:
            await waiter.future
            return

        current_task = asyncio.current_task()
        cancel_task: asyncio.Task[bool] = asyncio.create_task(cancel_event.wait())

        def _on_cancel_done(task: asyncio.Task[bool]) -> None:
            if not task.cancelled() and not waiter.future.done():
                waiter.cancelled = True
                waiter.future.cancel()

        cancel_task.add_done_callback(_on_cancel_done)
        try:
            await waiter.future
        finally:
            cancel_task.remove_done_callback(_on_cancel_done)
            if not cancel_task.done():
                cancel_task.cancel()
                cancelling_before = (
                    current_task.cancelling() if current_task is not None else 0
                )
                try:
                    await cancel_task
                except asyncio.CancelledError:
                    if (
                        current_task is not None
                        and current_task.cancelling() > cancelling_before
                    ):
                        raise
            else:
                with contextlib.suppress(asyncio.CancelledError):
                    cancel_task.result()

    async def acquire(
        self,
        priority: Priority = "monitor",
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        """Acquire a globally paced request slot with interactive priority over monitor."""
        if priority not in _PRIORITY_RANK:
            raise ValueError(f"Unsupported priority {priority!r}; expected 'interactive'|'monitor'")

        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("RateLimiter acquire cancelled before wait")

        # Fast path: no waiters queued, no inflight waiter, no active drain task,
        # and spacing window already elapsed.
        if (
            not self._has_active_work()
            and (self._drain_task is None or self._drain_task.done())
            and self._remaining_gap() <= 0.0
        ):
            self._record_grant(self._clock())
            return

        loop = asyncio.get_running_loop()
        self._seq += 1
        waiter = _Waiter(
            priority_rank=_PRIORITY_RANK[priority],
            seq=self._seq,
            future=loop.create_future(),
            settled=loop.create_future(),
            cancel_event=cancel_event,
        )
        heapq.heappush(self._waiters, waiter)
        self._ensure_drain_task()

        try:
            await self._wait_for_slot(waiter, cancel_event)
        except BaseException:
            waiter.cancelled = True
            self._settle_waiter(waiter)
            if cancel_event is not None and cancel_event.is_set():
                await self._cancel_drain_if_idle()
            else:
                self._cancel_drain_if_idle_nowait()
            raise

        if cancel_event is not None and cancel_event.is_set():
            waiter.cancelled = True
            self._settle_waiter(waiter)
            await self._cancel_drain_if_idle()
            raise asyncio.CancelledError("RateLimiter acquire cancelled")

        # Synchronous grant completion: record timestamp and release _drain_queue
        # with zero further awaits so the caller runs immediately at this timestamp.
        try:
            self._record_grant(self._clock())
        finally:
            self._settle_waiter(waiter)
