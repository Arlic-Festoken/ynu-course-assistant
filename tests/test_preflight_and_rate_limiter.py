from __future__ import annotations

import asyncio
import itertools
import math
import platform
from datetime import datetime
from pathlib import Path
from typing import Literal

import httpx
import pytest

from ynu_course_assistant.config import AppConfig
from ynu_course_assistant.engine import (
    PreflightReport,
    RateLimiter,
    SafetyTelemetry,
    run_preflight,
)
from ynu_course_assistant.engine.rate_limiter import SERVER_ERROR_MAX_OUTAGE_FAILURES
from ynu_course_assistant.mock_server import create_mock_ynu_app
from ynu_course_assistant.protocol import YnuApiClient


async def test_preflight_reports_reachability_and_os_tips(
    clean_ynu_env: None,
    tmp_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_app, _state = create_mock_ynu_app()
    asgi_transport = httpx.ASGITransport(app=mock_app)

    # 1. Reachable local mock mode on macOS
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr(platform, "mac_ver", lambda: ("14.6.1", ("", "", ""), "arm64"))

    cfg_local = AppConfig(
        data_dir=tmp_data_dir,
        mock=True,
        base_url="https://xk.ynu.edu.cn",
    )
    async with YnuApiClient.from_config(cfg_local, transport=asgi_transport) as client:
        report = await run_preflight(cfg_local, client)

    assert isinstance(report, PreflightReport)
    assert report.os_name == "macOS"
    assert report.os_version == "14.6.1"
    assert report.python_version == platform.python_version()
    # local_time_iso must be valid timezone-aware ISO-8601
    parsed_time = datetime.fromisoformat(report.local_time_iso)
    assert parsed_time.tzinfo is not None
    assert report.target_base_url == client.base_url
    assert report.target_base_url.startswith("https://xk.ynu.edu.cn")
    assert report.reachable is True
    assert report.ready_for_login is True
    assert report.http_status == 200
    assert report.latency_ms >= 0.0
    assert isinstance(report.clock_offset_ms, int)
    assert report.mode == "mock"
    assert report.network_exposure == "local"
    assert report.keep_awake_command == "caffeinate -di"
    assert "caffeinate" in report.keep_awake_tip

    warnings_joined = "\n".join(report.warnings).lower()
    # Always includes single-session anti-kickout + add-only / manual-CAPTCHA compliance
    assert any(
        kw in warnings_joined for kw in ("single-session", "单会话", "kick", "互踢")
    ), report.warnings
    assert any(
        kw in warnings_joined for kw in ("add-only", "不退课", "仅加选")
    ), report.warnings
    assert any(
        kw in warnings_joined for kw in ("captcha", "验证码")
    ), report.warnings
    # Local mode should NOT emit LAN warnings
    assert "private wi-fi" not in warnings_joined
    assert "hotspot" not in warnings_joined

    # 2. LAN mode (writable) on Windows
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(platform, "release", lambda: "11")
    cfg_lan = AppConfig(
        data_dir=tmp_data_dir,
        mock=False,
        lan=True,
        lan_readonly=False,
        base_url="https://xk.ynu.edu.cn",
    )
    async with YnuApiClient.from_config(cfg_lan, transport=asgi_transport) as client:
        report_lan = await run_preflight(cfg_lan, client)

    assert report_lan.os_name == "Windows"
    assert report_lan.os_version == "11"
    assert report_lan.keep_awake_command is None
    assert report_lan.keep_awake_tip.strip() != ""
    assert report_lan.mode == "real"
    assert report_lan.network_exposure == "lan"
    lan_warnings = "\n".join(report_lan.warnings).lower()
    assert "wi-fi" in lan_warnings or "hotspot" in lan_warnings or "热点" in lan_warnings
    assert "read-only" not in lan_warnings and "只读" not in lan_warnings

    # 3. LAN read-only mode on Linux
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "release", lambda: "6.8.0")
    cfg_lan_ro = AppConfig(
        data_dir=tmp_data_dir,
        mock=False,
        lan_readonly=True,
        base_url="https://xk.ynu.edu.cn",
    )
    async with YnuApiClient.from_config(cfg_lan_ro, transport=asgi_transport) as client:
        report_ro = await run_preflight(cfg_lan_ro, client)

    assert report_ro.os_name == "Linux"
    assert report_ro.os_version == "6.8.0"
    assert report_ro.keep_awake_command is not None
    assert report_ro.keep_awake_command.startswith("systemd-inhibit --what=sleep")
    assert "systemd-inhibit" in report_ro.keep_awake_tip
    assert report_ro.network_exposure == "lan_readonly"
    ro_warnings = "\n".join(report_ro.warnings).lower()
    assert "wi-fi" in ro_warnings or "hotspot" in ro_warnings or "热点" in ro_warnings
    assert "read-only" in ro_warnings or "readonly" in ro_warnings or "只读" in ro_warnings

    # 4. Failing transport (network unreachable) -> actionable campus network / VPN guidance
    def _failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    failing_transport = httpx.MockTransport(_failing_handler)
    async with YnuApiClient.from_config(cfg_local, transport=failing_transport) as client:
        report_down = await run_preflight(cfg_local, client)

    assert report_down.reachable is False
    assert report_down.ready_for_login is False
    assert report_down.http_status is None
    down_text = (report_down.detail + "\n" + "\n".join(report_down.warnings)).lower()
    assert "vpn" in down_text
    assert "campus" in down_text or "校园网" in down_text

    # 5. Upstream 503 -> reachable=False, ready_for_login=False, guidance present
    def _error_503_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable", request=request)

    err_transport = httpx.MockTransport(_error_503_handler)
    async with YnuApiClient.from_config(cfg_local, transport=err_transport) as client:
        report_503 = await run_preflight(cfg_local, client)

    assert report_503.reachable is False
    assert report_503.ready_for_login is False
    assert report_503.http_status == 503
    text_503 = (report_503.detail + "\n" + "\n".join(report_503.warnings)).lower()
    assert "vpn" in text_503
    assert "campus" in text_503 or "校园网" in text_503

    # 6. Unknown/other OS fallback
    monkeypatch.setattr(platform, "system", lambda: "FreeBSD")
    monkeypatch.setattr(platform, "release", lambda: "14.1")
    async with YnuApiClient.from_config(cfg_local, transport=asgi_transport) as client:
        report_other = await run_preflight(cfg_local, client)
    assert report_other.os_name == "FreeBSD"
    assert report_other.os_version == "14.1"
    assert report_other.keep_awake_command is None
    assert report_other.keep_awake_tip.strip() != ""


async def test_rate_limiter_enforces_spacing_and_interactive_priority() -> None:
    now = 100.0
    sleep_calls: list[float] = []

    def fake_clock() -> float:
        return now

    async def fake_sleeper(delay: float) -> None:
        nonlocal now
        sleep_calls.append(delay)
        await asyncio.sleep(0)
        now += delay

    limiter = RateLimiter(
        poll_interval_min_sec=10.0,
        poll_interval_max_sec=18.0,
        min_request_gap_sec=2.0,
        clock=fake_clock,
        sleeper=fake_sleeper,
    )

    grants: list[tuple[str, float]] = []

    # Slot 1 acquires immediately with zero sleeps
    await limiter.acquire("monitor")
    grants.append(("initial", fake_clock()))
    assert grants[0][1] == 100.0
    assert sleep_calls == []

    # Immediately queue 2 monitors and 2 interactives while cooling down.
    # Interactive waiters MUST acquire ahead of monitor waiters, with FIFO inside each tier.
    async def _worker(label: str, priority: str) -> None:
        if priority == "interactive":
            await limiter.acquire("interactive")
        else:
            await limiter.acquire("monitor")
        grants.append((label, fake_clock()))

    m1 = asyncio.create_task(_worker("m1", "monitor"))
    m2 = asyncio.create_task(_worker("m2", "monitor"))
    i1 = asyncio.create_task(_worker("i1", "interactive"))
    i2 = asyncio.create_task(_worker("i2", "interactive"))
    await asyncio.gather(m1, m2, i1, i2)

    assert [label for label, _ in grants] == ["initial", "i1", "i2", "m1", "m2"]
    timestamps = [ts for _, ts in grants]
    for prev_ts, curr_ts in itertools.pairwise(timestamps):
        assert curr_ts - prev_ts >= 2.0

    # Also verify advance-before-yield fake sleeper preserves >= 2.0s observed deltas
    now_fast = 200.0

    async def advance_first_sleeper(delay: float) -> None:
        nonlocal now_fast
        now_fast += delay
        await asyncio.sleep(0)

    fast_limiter = RateLimiter(
        min_request_gap_sec=2.0,
        clock=lambda: now_fast,
        sleeper=advance_first_sleeper,
    )
    fast_grants: list[tuple[str, float]] = []
    await fast_limiter.acquire("monitor")
    fast_grants.append(("first", now_fast))

    async def _fast_worker(label: str, priority: str) -> None:
        if priority == "interactive":
            await fast_limiter.acquire("interactive")
        else:
            await fast_limiter.acquire("monitor")
        fast_grants.append((label, now_fast))

    fm = asyncio.create_task(_fast_worker("m", "monitor"))
    fi = asyncio.create_task(_fast_worker("i", "interactive"))
    await asyncio.gather(fm, fi)
    assert [label for label, _ in fast_grants] == ["first", "i", "m"]
    for prev_ts, curr_ts in itertools.pairwise([ts for _, ts in fast_grants]):
        assert curr_ts - prev_ts >= 2.0

    # Unsupported priority raises ValueError
    with pytest.raises(ValueError):
        await limiter.acquire("urgent")  # type: ignore[arg-type]

    # Pre-set cancel_event must abort immediately without consuming a slot
    pre_cancelled = asyncio.Event()
    pre_cancelled.set()
    now += 5.0  # cooldown already satisfied
    before_cancel_ts = now
    with pytest.raises(asyncio.CancelledError):
        await limiter.acquire("monitor", cancel_event=pre_cancelled)
    # Next real acquire must still succeed immediately (slot was NOT consumed)
    sleeps_before = len(sleep_calls)
    await limiter.acquire("interactive")
    assert fake_clock() == before_cancel_ts
    assert len(sleep_calls) == sleeps_before

    # Mid-wait cancellation using a gated sleeper:
    # Monitor waiter cancelled while sleeping must abort promptly WITHOUT starving interactive.
    gate_now = 500.0
    sleeper_entered = asyncio.Event()
    release_gate = asyncio.Event()

    def gate_clock() -> float:
        return gate_now

    async def gated_sleeper(delay: float) -> None:
        nonlocal gate_now
        sleeper_entered.set()
        await release_gate.wait()
        gate_now += delay

    gated_limiter = RateLimiter(
        min_request_gap_sec=2.0,
        clock=gate_clock,
        sleeper=gated_sleeper,
    )
    await gated_limiter.acquire("monitor")  # t = 500.0

    stop_monitor = asyncio.Event()
    cancelled_task = asyncio.create_task(
        gated_limiter.acquire("monitor", cancel_event=stop_monitor)
    )
    survivor_task = asyncio.create_task(gated_limiter.acquire("monitor"))

    await sleeper_entered.wait()
    stop_monitor.set()

    # Cancelled waiter exits promptly even while sleeper gate is still blocked!
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(cancelled_task, timeout=1.0)
    assert not survivor_task.done()

    # Now release cooldown gate -> survivor acquires cleanly at t = 502.0
    release_gate.set()
    await asyncio.wait_for(survivor_task, timeout=1.0)
    assert gate_clock() == 502.0

    # Mid-wait cancellation of the SOLE waiter cancels the cooldown sleep without consuming a slot
    solo_entered = asyncio.Event()
    solo_gate = asyncio.Event()
    solo_now = 700.0

    async def solo_sleeper(delay: float) -> None:
        nonlocal solo_now
        solo_entered.set()
        await solo_gate.wait()
        solo_now += delay

    solo_limiter = RateLimiter(
        min_request_gap_sec=2.0,
        clock=lambda: solo_now,
        sleeper=solo_sleeper,
    )
    await solo_limiter.acquire("monitor")  # t = 700.0
    solo_cancel = asyncio.Event()
    solo_task = asyncio.create_task(solo_limiter.acquire("monitor", cancel_event=solo_cancel))
    await solo_entered.wait()
    solo_cancel.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(solo_task, timeout=1.0)

    # Advance clock past 702.0 -> next acquire succeeds immediately without entering sleeper
    solo_entered.clear()
    solo_now = 702.0
    await asyncio.wait_for(solo_limiter.acquire("interactive"), timeout=1.0)
    assert not solo_entered.is_set()

    # External task.cancel() on a waiting task aborts cleanly without starving another waiter
    ext_now = 900.0
    ext_entered = asyncio.Event()
    ext_gate = asyncio.Event()

    async def ext_sleeper(delay: float) -> None:
        nonlocal ext_now
        ext_entered.set()
        await ext_gate.wait()
        ext_now += delay

    ext_limiter = RateLimiter(
        min_request_gap_sec=2.0,
        clock=lambda: ext_now,
        sleeper=ext_sleeper,
    )
    await ext_limiter.acquire("monitor")  # t = 900.0
    victim = asyncio.create_task(ext_limiter.acquire("interactive"))
    bystander = asyncio.create_task(ext_limiter.acquire("monitor"))
    await ext_entered.wait()
    victim.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(victim, timeout=1.0)
    ext_gate.set()
    await asyncio.wait_for(bystander, timeout=1.0)
    assert ext_now == 902.0


def test_rate_limiter_backoff_progression_and_circuit_pause() -> None:
    limiter = RateLimiter(
        poll_interval_min_sec=10.0,
        poll_interval_max_sec=18.0,
        min_request_gap_sec=2.0,
        rng=lambda lo, hi: (lo + hi) / 2.0,
    )

    assert limiter.poll_interval_min_sec == 10.0
    assert limiter.poll_interval_max_sec == 18.0
    assert limiter.min_request_gap_sec == 2.0
    assert limiter.consecutive_rate_limits == 0
    assert limiter.consecutive_server_errors == 0
    assert limiter.next_cycle_delay() == 14.0

    # Read-only properties
    with pytest.raises(AttributeError):
        limiter.poll_interval_min_sec = 5.0  # type: ignore[misc]
    with pytest.raises(AttributeError):
        limiter.consecutive_rate_limits = 9  # type: ignore[misc]

    # Rate-limit backoff progression: 30 -> 60 -> (pause, 120)
    assert limiter.record_rate_limit() == (False, 30.0)
    assert limiter.consecutive_rate_limits == 1
    assert limiter.record_rate_limit() == (False, 60.0)
    assert limiter.consecutive_rate_limits == 2
    assert limiter.record_rate_limit() == (True, 120.0)
    assert limiter.consecutive_rate_limits == 3
    assert limiter.record_rate_limit() == (True, 120.0)
    assert limiter.consecutive_rate_limits == 4

    # Success resets counters
    limiter.record_success()
    assert limiter.consecutive_rate_limits == 0
    assert limiter.consecutive_server_errors == 0
    assert limiter.record_rate_limit() == (False, 30.0)

    # Server-error outage recovery progression (jittered midpoint under deterministic rng):
    # 1st: (False, 0.0), 2nd: 15.0, 3rd: 30.0, 4th: 60.0, 5th: 90.0, 6th..29th: 120.0, 30th: pause
    assert limiter.record_server_error() == (False, 0.0)
    assert limiter.consecutive_server_errors == 1
    assert limiter.record_server_error() == (False, 15.0)
    assert limiter.consecutive_server_errors == 2
    assert limiter.record_server_error() == (False, 30.0)
    assert limiter.consecutive_server_errors == 3
    assert limiter.record_server_error() == (False, 60.0)
    assert limiter.consecutive_server_errors == 4
    assert limiter.record_server_error() == (False, 90.0)
    assert limiter.consecutive_server_errors == 5
    assert limiter.record_server_error() == (False, 120.0)
    assert limiter.consecutive_server_errors == 6
    assert limiter.telemetry(recovering=True).safety_level == "recovering"

    for expected in range(7, SERVER_ERROR_MAX_OUTAGE_FAILURES):
        paused, delay = limiter.record_server_error()
        assert paused is False
        assert delay == 120.0
        assert limiter.consecutive_server_errors == expected

    assert limiter.record_server_error() == (True, 120.0)
    assert limiter.consecutive_server_errors == SERVER_ERROR_MAX_OUTAGE_FAILURES

    # reset_breaker clears both counters
    limiter.reset_breaker()
    assert limiter.consecutive_rate_limits == 0
    assert limiter.consecutive_server_errors == 0
    assert limiter.record_server_error() == (False, 0.0)

    # Valid update_intervals
    limiter.update_intervals(5.0, 5.0)
    assert limiter.poll_interval_min_sec == 5.0
    assert limiter.poll_interval_max_sec == 5.0
    assert limiter.next_cycle_delay() == 5.0

    limiter.update_intervals(120.0, 300.0)
    assert limiter.poll_interval_min_sec == 120.0
    assert limiter.poll_interval_max_sec == 300.0
    assert limiter.next_cycle_delay() == 210.0

    # Invalid update_intervals rejected atomically without mutating state
    invalid_pairs: list[tuple[float, float]] = [
        (4.99, 10.0),
        (0.0, 10.0),
        (-5.0, 10.0),
        (120.01, 150.0),
        (20.0, 19.99),
        (10.0, 300.01),
        (math.nan, 20.0),
        (10.0, math.nan),
        (math.inf, 20.0),
        (10.0, math.inf),
        (-math.inf, 20.0),
    ]
    for min_sec, max_sec in invalid_pairs:
        with pytest.raises(ValueError):
            limiter.update_intervals(min_sec, max_sec)
    assert limiter.poll_interval_min_sec == 120.0
    assert limiter.poll_interval_max_sec == 300.0

    # Constructor validates min_request_gap_sec and poll intervals
    with pytest.raises(ValueError):
        RateLimiter(min_request_gap_sec=1.99)
    with pytest.raises(ValueError):
        RateLimiter(min_request_gap_sec=math.nan)
    with pytest.raises(ValueError):
        RateLimiter(min_request_gap_sec=math.inf)
    with pytest.raises(ValueError):
        RateLimiter(poll_interval_min_sec=4.0, poll_interval_max_sec=10.0)
    with pytest.raises(ValueError):
        RateLimiter(poll_interval_min_sec=10.0, poll_interval_max_sec=301.0)
    with pytest.raises(ValueError):
        RateLimiter(poll_interval_min_sec=20.0, poll_interval_max_sec=10.0)
    with pytest.raises(ValueError):
        limiter.update_intervals(10.0, 10**400)
    with pytest.raises(ValueError):
        RateLimiter(min_request_gap_sec=10**400)


class _SignalingCancelEvent(asyncio.Event):
    """Test Event whose wait() pauses inside cancellation cleanup for deterministic races."""

    def __init__(self) -> None:
        super().__init__()
        self.cleanup_started = asyncio.Event()
        self.allow_cleanup_finish = asyncio.Event()

    async def wait(self) -> Literal[True]:
        try:
            return await super().wait()
        except asyncio.CancelledError:
            self.cleanup_started.set()
            await self.allow_cleanup_finish.wait()
            raise


async def test_preflight_rejects_403_404_429_as_not_ready_with_actionable_guidance(
    clean_ynu_env: None,
    tmp_data_dir: Path,
) -> None:
    cfg = AppConfig(data_dir=tmp_data_dir, mock=False, base_url="https://xk.ynu.edu.cn")

    # 302 redirect is still considered ready_for_login (200 <= status < 400)
    transport_302 = httpx.MockTransport(
        lambda req: httpx.Response(302, headers={"Location": "/login"}, request=req)
    )
    async with YnuApiClient.from_config(cfg, transport=transport_302) as client:
        report_302 = await run_preflight(cfg, client)
    assert report_302.reachable is True
    assert report_302.http_status == 302
    assert report_302.ready_for_login is True
    assert report_302.detail == "OK (HTTP 302)"

    # 403 -> reachable=True, ready_for_login=False, campus-network/VPN/WAF guidance
    transport_403 = httpx.MockTransport(
        lambda req: httpx.Response(403, text="Forbidden", request=req)
    )
    async with YnuApiClient.from_config(cfg, transport=transport_403) as client:
        report_403 = await run_preflight(cfg, client)
    assert report_403.reachable is True
    assert report_403.http_status == 403
    assert report_403.ready_for_login is False
    assert "403" in report_403.detail
    assert "校园网" in report_403.detail or "VPN" in report_403.detail
    warnings_403 = "\n".join(report_403.warnings)
    assert "403" in warnings_403
    assert "WAF" in warnings_403
    assert "VPN" in warnings_403 or "校园网" in warnings_403

    # 404 -> reachable=True, ready_for_login=False, wrong base_url guidance
    transport_404 = httpx.MockTransport(
        lambda req: httpx.Response(404, text="Not Found", request=req)
    )
    async with YnuApiClient.from_config(cfg, transport=transport_404) as client:
        report_404 = await run_preflight(cfg, client)
    assert report_404.reachable is True
    assert report_404.http_status == 404
    assert report_404.ready_for_login is False
    assert "404" in report_404.detail
    assert "base_url" in report_404.detail
    warnings_404 = "\n".join(report_404.warnings)
    assert "404" in warnings_404
    assert "base_url" in warnings_404

    # 429 -> reachable=True, ready_for_login=False, rate-limit/WAF guidance
    transport_429 = httpx.MockTransport(
        lambda req: httpx.Response(429, text="Too Many Requests", request=req)
    )
    async with YnuApiClient.from_config(cfg, transport=transport_429) as client:
        report_429 = await run_preflight(cfg, client)
    assert report_429.reachable is True
    assert report_429.http_status == 429
    assert report_429.ready_for_login is False
    assert "429" in report_429.detail
    assert "限流" in report_429.detail or "WAF" in report_429.detail
    warnings_429 = "\n".join(report_429.warnings)
    assert "429" in warnings_429
    assert "WAF" in warnings_429
    assert "限流" in warnings_429 or "频繁" in warnings_429


async def test_rate_limiter_cancel_event_with_advance_first_sleeper_and_cleanup_cancellation() -> (
    None
):
    # Part 1: Two queued waiters BOTH passing cancel_event under advance-before-yield sleeper
    # must still observe timestamps >= 2.0s apart.
    now = 200.0
    sleep_calls: list[float] = []

    async def advance_first_sleeper(delay: float) -> None:
        nonlocal now
        sleep_calls.append(delay)
        now += delay
        await asyncio.sleep(0)

    limiter = RateLimiter(
        min_request_gap_sec=2.0,
        clock=lambda: now,
        sleeper=advance_first_sleeper,
    )
    grants: list[tuple[str, float]] = []
    await limiter.acquire("monitor")
    grants.append(("first", now))

    ev1 = asyncio.Event()
    ev2 = asyncio.Event()

    async def _worker(label: str, ev: asyncio.Event) -> None:
        await limiter.acquire("monitor", cancel_event=ev)
        grants.append((label, now))

    t1 = asyncio.create_task(_worker("w1", ev1))
    t2 = asyncio.create_task(_worker("w2", ev2))
    await asyncio.gather(t1, t2)

    assert [label for label, _ in grants] == ["first", "w1", "w2"]
    for prev_ts, curr_ts in itertools.pairwise([ts for _, ts in grants]):
        assert curr_ts - prev_ts >= 2.0
    assert sleep_calls == [2.0, 2.0]

    # Part 2: If cancel_event fires during cancel_task cleanup, the waiter raises CancelledError
    # without mutating _last_grant_at and the next queued waiter acquires with ZERO wasted sleep!
    race_now = 300.0
    race_sleeps: list[float] = []

    async def race_sleeper(delay: float) -> None:
        nonlocal race_now
        race_sleeps.append(delay)
        race_now += delay
        await asyncio.sleep(0)

    race_limiter = RateLimiter(
        min_request_gap_sec=2.0,
        clock=lambda: race_now,
        sleeper=race_sleeper,
    )
    await race_limiter.acquire("monitor")  # t = 300.0

    sig_ev = _SignalingCancelEvent()
    w1_task = asyncio.create_task(race_limiter.acquire("interactive", cancel_event=sig_ev))
    w2_task = asyncio.create_task(race_limiter.acquire("monitor"))

    # Wait until w1's future resolved and w1 is cleaning up cancel_task
    await asyncio.wait_for(sig_ev.cleanup_started.wait(), timeout=1.0)
    assert race_sleeps == [2.0]
    assert race_now == 302.0

    # Set cancel_event during cleanup, then allow cleanup to finish
    sig_ev.set()
    sig_ev.allow_cleanup_finish.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(w1_task, timeout=1.0)

    # w2 must acquire immediately at t = 302.0 with NO extra 2.0s sleep!
    await asyncio.wait_for(w2_task, timeout=1.0)
    assert race_now == 302.0
    assert race_sleeps == [2.0]


async def test_rate_limiter_external_cancel_during_cancel_task_cleanup() -> None:
    now = 400.0
    sleep_calls: list[float] = []

    async def fast_sleeper(delay: float) -> None:
        nonlocal now
        sleep_calls.append(delay)
        now += delay
        await asyncio.sleep(0)

    limiter = RateLimiter(
        min_request_gap_sec=2.0,
        clock=lambda: now,
        sleeper=fast_sleeper,
    )
    await limiter.acquire("monitor")  # t = 400.0

    sig_ev = _SignalingCancelEvent()
    outer = asyncio.create_task(limiter.acquire("monitor", cancel_event=sig_ev))

    # Wait until waiter.future resolved and outer is suspended inside `await cancel_task`
    await asyncio.wait_for(sig_ev.cleanup_started.wait(), timeout=1.0)
    assert now == 402.0
    assert sleep_calls == [2.0]

    # Externally cancel the outer task while it is awaiting cancel_task cleanup
    outer.cancel()
    sig_ev.allow_cleanup_finish.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(outer, timeout=1.0)

    # _last_grant_at must still be 400.0 (NOT mutated to 402.0), so a new acquire at t=402.0
    # succeeds immediately without invoking the sleeper!
    await asyncio.wait_for(limiter.acquire("interactive"), timeout=1.0)
    assert now == 402.0
    assert sleep_calls == [2.0]


async def test_rate_limiter_mid_cooldown_interactive_preemption() -> None:
    now = 500.0
    first_sleep_entered = asyncio.Event()
    first_sleep_gate = asyncio.Event()
    sleep_count = 0

    async def gated_first_sleeper(delay: float) -> None:
        nonlocal now, sleep_count
        sleep_count += 1
        if sleep_count == 1:
            first_sleep_entered.set()
            await first_sleep_gate.wait()
        else:
            await asyncio.sleep(0)
        now += delay

    limiter = RateLimiter(
        min_request_gap_sec=2.0,
        clock=lambda: now,
        sleeper=gated_first_sleeper,
    )
    grants: list[tuple[str, float]] = []

    await limiter.acquire("monitor")  # t = 500.0
    grants.append(("initial", now))

    async def _run(label: str, priority: Literal["interactive", "monitor"]) -> None:
        await limiter.acquire(priority)
        grants.append((label, now))

    # Enqueue ONLY monitor first and wait until _drain_queue is genuinely inside the sleeper
    monitor_task = asyncio.create_task(_run("monitor", "monitor"))
    await asyncio.wait_for(first_sleep_entered.wait(), timeout=1.0)

    # Now enqueue interactive mid-cooldown and release the sleeper gate
    interactive_task = asyncio.create_task(_run("interactive", "interactive"))
    await asyncio.sleep(0)
    first_sleep_gate.set()

    await asyncio.wait_for(asyncio.gather(monitor_task, interactive_task), timeout=1.0)

    assert grants == [("initial", 500.0), ("interactive", 502.0), ("monitor", 504.0)]


async def test_rate_limiter_propagates_sleeper_exception_and_skips_dead_waiters() -> None:
    now = 600.0
    sleeper_entered = asyncio.Event()
    fail_gate = asyncio.Event()

    async def failing_sleeper(_delay: float) -> None:
        sleeper_entered.set()
        await fail_gate.wait()
        raise RuntimeError("sleeper failed")

    limiter = RateLimiter(
        min_request_gap_sec=2.0,
        clock=lambda: now,
        sleeper=failing_sleeper,
    )
    await limiter.acquire("monitor")  # t = 600.0

    cancel_ev = asyncio.Event()
    dead_waiter = asyncio.create_task(limiter.acquire("monitor", cancel_event=cancel_ev))
    live_interactive = asyncio.create_task(limiter.acquire("interactive"))
    live_monitor = asyncio.create_task(limiter.acquire("monitor"))

    await asyncio.wait_for(sleeper_entered.wait(), timeout=1.0)
    # Mark one waiter dead before the sleeper raises so fan-out must skip it cleanly
    cancel_ev.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(dead_waiter, timeout=1.0)

    fail_gate.set()
    with pytest.raises(RuntimeError, match="sleeper failed"):
        await asyncio.wait_for(live_interactive, timeout=1.0)
    with pytest.raises(RuntimeError, match="sleeper failed"):
        await asyncio.wait_for(live_monitor, timeout=1.0)


async def test_rate_limiter_rolling_budget_adaptive_latency_and_retry_after() -> None:
    now = 1_000.0
    sleeps: list[float] = []

    async def fake_sleeper(delay: float) -> None:
        nonlocal now
        sleeps.append(delay)
        now += delay

    limiter = RateLimiter(
        poll_interval_min_sec=10.0,
        poll_interval_max_sec=10.0,
        min_request_gap_sec=2.0,
        max_requests_per_minute=6,
        clock=lambda: now,
        sleeper=fake_sleeper,
    )

    # First 6 requests space out by 2.0s each: t = 1000, 1002, 1004, 1006, 1008, 1010.
    for _ in range(6):
        await limiter.acquire("monitor")
    assert now == pytest.approx(1010.0)

    # 7th request hits the 6-req/60s rolling budget -> must wait until t = 1060.0 (+50.0s).
    await limiter.acquire("monitor")
    assert now == pytest.approx(1060.0)
    assert sleeps[-1] == pytest.approx(50.0)

    # Adaptive latency slowdown scales multiplier 1.0 -> 1.5 (>2000ms) -> 2.0 (>4000ms)
    assert limiter.adaptive_multiplier == pytest.approx(1.0)
    limiter.observe_latency(2600.0)
    assert limiter.adaptive_multiplier == pytest.approx(1.5)
    assert limiter.effective_min_gap_sec == pytest.approx(3.0)
    assert limiter.next_cycle_delay() == pytest.approx(15.0)

    # Feed high latency samples so EWMA crosses 4000ms
    for _ in range(6):
        limiter.observe_latency(4800.0)
    assert limiter.adaptive_multiplier == pytest.approx(2.0)
    assert limiter.effective_min_gap_sec == pytest.approx(4.0)
    assert limiter.next_cycle_delay() == pytest.approx(20.0)

    # Fast latency samples recover EWMA smoothly back to 1.0x
    for _ in range(15):
        limiter.observe_latency(180.0)
    assert limiter.adaptive_multiplier == pytest.approx(1.0)

    # Upstream Retry-After overrides default 30s step-1 backoff
    paused_1, delay_1 = limiter.record_rate_limit(retry_after_sec=45.0)
    assert paused_1 is False
    assert delay_1 == pytest.approx(45.0)
    telem = limiter.telemetry()
    assert isinstance(telem, SafetyTelemetry)
    assert telem.safety_level == "throttled"
    assert telem.adaptive_multiplier == pytest.approx(2.5)
    assert telem.max_requests_per_minute == 6

    paused_telem = limiter.telemetry(paused=True)
    assert paused_telem.safety_level == "paused"
