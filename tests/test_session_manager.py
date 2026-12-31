from __future__ import annotations

import asyncio
import base64
import os
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from ynu_course_assistant.config import AppConfig
from ynu_course_assistant.engine import (
    AppEvent,
    BatchNotFoundError,
    ChallengeInvalidError,
    EventBus,
    Notifier,
    Priority,
    RateLimiter,
    SessionManager,
    SessionNotActiveError,
    SessionSnapshot,
    SessionState,
)
from ynu_course_assistant.engine.session_manager import _detect_image_mime
from ynu_course_assistant.mock_server import MockYnuState, create_mock_ynu_app
from ynu_course_assistant.protocol import AuthExpiredSignal, YnuApiClient, YnuProtocolError
from ynu_course_assistant.storage.db import StateDB, WatchStatus
from ynu_course_assistant.storage.session_store import SessionStore, StoredSession

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MOCK_BASE_URL = "http://mock.ynu.local"


def _make_mock_client() -> tuple[YnuApiClient, MockYnuState]:
    app, state = create_mock_ynu_app()
    transport = httpx.ASGITransport(app=app)
    client = YnuApiClient(
        base_url=MOCK_BASE_URL,
        verify_tls=False,
        transport=transport,
    )
    return client, state


def _batch_probe_count(state: MockYnuState) -> int:
    return sum(
        1 for req in state.recorded_requests if req["path"].endswith("/elective/batch.do")
    )


async def _login_via_manager(
    manager: SessionManager,
    *,
    student_code: str = "2023100001",
    password: str = "SuperSecret#Pass99",
    verify_code: str = "1234",
) -> SessionSnapshot:
    challenge_id, _ = await manager.start_captcha()
    return await manager.submit_login(
        challenge_id=challenge_id,
        student_code=student_code,
        password=password,
        verify_code=verify_code,
    )


async def test_captcha_challenge_lifecycle_and_login_persistence(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    now = [1000.0]
    bus = EventBus()
    client, mock_state = _make_mock_client()
    manager = SessionManager(
        config=app_config,
        client=client,
        session_store=session_store,
        db=state_db,
        event_bus=bus,
        clock=lambda: now[0],
        captcha_ttl_sec=120.0,
        max_pending_challenges=3,
    )
    try:
        sub = bus.subscribe()

        # Unknown challenge_id fails
        with pytest.raises(ChallengeInvalidError):
            await manager.submit_login("nonexistent-id", "2023100001", "Pass123!", "1234")

        # 1. Start CAPTCHA returns challenge_id + valid base64 PNG data URI
        c1, data_uri = await manager.start_captcha()
        assert c1
        assert data_uri.startswith("data:image/png;base64,")
        decoded = base64.b64decode(data_uri.split(",", 1)[1])
        assert decoded.startswith(PNG_MAGIC)
        assert _detect_image_mime(b"\xff\xd8\xff\xe0jpeg") == "image/jpeg"
        assert _detect_image_mime(b"GIF89a...") == "image/gif"
        assert _detect_image_mime(b"unknown-bytes") == "image/png"

        # 2. TTL expiration raises ChallengeInvalidError
        now[0] += 121.0
        with pytest.raises(ChallengeInvalidError):
            await manager.submit_login(c1, "2023100001", "Pass123!", "1234")

        # 3. Exceeding max_pending_challenges (3) evicts the oldest challenge
        ch_ids: list[str] = []
        for _ in range(4):
            cid, _ = await manager.start_captcha()
            ch_ids.append(cid)
            now[0] += 1.0

        with pytest.raises(ChallengeInvalidError):
            await manager.submit_login(ch_ids[0], "2023100001", "Pass123!", "1234")

        # 4. Login succeeds using latest valid challenge
        secret_password = "SuperSecret#Password42"
        snap = await manager.submit_login(
            challenge_id=ch_ids[-1],
            student_code="2023100001",
            password=secret_password,
            verify_code="1234",
        )
        assert snap.state == SessionState.ACTIVE
        assert snap.generation == 1
        assert snap.student_code == "2023100001"
        assert snap.campus == "02"
        assert snap.campus_name == "呈贡校区"
        assert snap.batch_code == "2026-2027-1-ROUND2"
        assert snap.batch_name == "2026秋季第二轮补退选"
        assert len(snap.available_batches) == 2
        assert snap.last_activity_at is not None

        # 5. Reusing the already-consumed challenge_id raises ChallengeInvalidError
        with pytest.raises(ChallengeInvalidError):
            await manager.submit_login(
                challenge_id=ch_ids[-1],
                student_code="2023100001",
                password=secret_password,
                verify_code="1234",
            )

        # 6. Confirm xklcqr.do was called
        assert ("2026-2027-1-ROUND2", "2023100001") in mock_state.confirmed_batches

        # 7. Verify session.json saved with 0600 and ZERO password
        assert session_store.path.exists()
        if os.name == "posix":
            mode = stat.S_IMODE(session_store.path.stat().st_mode)
            assert mode == 0o600
        raw_session_text = session_store.path.read_text(encoding="utf-8")
        assert secret_password not in raw_session_text
        assert "password" not in raw_session_text.lower()

        # 8. Verify SessionSnapshot forbids extra fields and leaks ZERO credentials
        creds = manager.get_auth_context()
        assert creds.generation == 1
        assert creds.token
        assert creds.cookie_weu
        assert creds.cookie_jsessionid

        snap_dict = snap.model_dump()
        for forbidden_key in ("token", "cookie_weu", "cookie_jsessionid", "cookies", "password"):
            assert forbidden_key not in snap_dict
        snap_json = snap.model_dump_json()
        for secret_val in (creds.token, creds.cookie_weu, creds.cookie_jsessionid, secret_password):
            assert secret_val not in snap_json

        with pytest.raises(ValidationError):
            SessionSnapshot.model_validate({**snap_dict, "token": "leaked"})

        # 9. Verify EventBus event & audit logs contain ZERO secrets or passwords
        event = await asyncio.wait_for(anext(sub), timeout=1.0)
        assert event.type == "session_updated"
        event_json = event.model_dump_json()
        for secret_val in (creds.token, creds.cookie_weu, creds.cookie_jsessionid, secret_password):
            assert secret_val not in event_json

        logs = state_db.list_logs(limit=20)
        assert logs
        for entry in logs:
            combined = f"{entry.message} {entry.details_json}"
            for secret_val in (
                creds.token,
                creds.cookie_weu,
                creds.cookie_jsessionid,
                secret_password,
            ):
                assert secret_val not in combined

        # 10. Logout clears credentials, disk file, increments generation, and fences access
        logout_snap = await manager.logout()
        assert logout_snap.state == SessionState.LOGGED_OUT
        assert logout_snap.generation == 2
        assert logout_snap.student_code == ""
        assert not session_store.path.exists()
        with pytest.raises(SessionNotActiveError):
            manager.get_auth_context()

        await sub.aclose()
    finally:
        bus.close()
        await client.aclose()


async def test_startup_restore_valid_and_expired_sessions(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    client, mock_state = _make_mock_client()
    bus1 = EventBus()
    bus2 = EventBus()
    bus3 = EventBus()
    bus4 = EventBus()
    try:
        # 1. No session.json -> LOGGED_OUT
        m0 = SessionManager(app_config, client, session_store, state_db, bus1)
        snap0 = await m0.restore_from_disk()
        assert snap0.state == SessionState.LOGGED_OUT
        with pytest.raises(SessionNotActiveError):
            m0.get_auth_context()

        # 2. Login via m0 -> persists session.json
        await _login_via_manager(m0, student_code="2023100001")
        assert session_store.path.exists()

        # 3. Fresh manager restores valid session -> ACTIVE
        sub2 = bus2.subscribe()
        m1 = SessionManager(app_config, client, session_store, state_db, bus2)
        snap1 = await m1.restore_from_disk()
        assert snap1.state == SessionState.ACTIVE
        assert snap1.generation == 1
        assert snap1.student_code == "2023100001"
        assert snap1.batch_code == "2026-2027-1-ROUND2"
        assert snap1.campus == "02"
        assert snap1.available_batches
        assert m1.get_auth_context().generation == 1
        ev2 = await asyncio.wait_for(anext(sub2), timeout=1.0)
        assert ev2.type == "session_updated"
        await sub2.aclose()

        # 4. Transient rate-limit during restore does NOT crash startup and falls back gracefully
        mock_state.set_rate_limit_responses(1)
        m_rl = SessionManager(app_config, client, session_store, state_db, bus4)
        snap_rl = await m_rl.restore_from_disk()
        assert snap_rl.state == SessionState.EXPIRED
        assert snap_rl.student_code == "2023100001"
        # session.json preserved on transient error so user isn't needlessly wiped
        assert session_store.path.exists()

        # 5. Expire upstream session -> restore transitions to EXPIRED & clears session.json
        mock_state.expire_current_session()
        sub3 = bus3.subscribe()
        m2 = SessionManager(app_config, client, session_store, state_db, bus3)
        snap2 = await m2.restore_from_disk()
        assert snap2.state == SessionState.EXPIRED
        assert snap2.student_code == "2023100001"
        assert snap2.batch_code == "2026-2027-1-ROUND2"
        assert snap2.campus == "02"
        assert not session_store.path.exists()
        with pytest.raises(SessionNotActiveError):
            m2.get_auth_context()
        ev3 = await asyncio.wait_for(anext(sub3), timeout=1.0)
        assert ev3.type == "session_updated"
        await sub3.aclose()
    finally:
        for b in (bus1, bus2, bus3, bus4):
            b.close()
        await client.aclose()


async def test_stale_401_generation_does_not_expire_newer_session(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    bus = EventBus()
    client, mock_state = _make_mock_client()
    manager = SessionManager(app_config, client, session_store, state_db, bus)
    try:
        snap1 = await _login_via_manager(manager)
        assert snap1.generation == 1

        # Expire gen 1
        mock_state.expire_current_session()
        expired = await manager.handle_possible_expiry(request_generation=1)
        assert expired is True
        assert manager.snapshot().state == SessionState.EXPIRED

        # Login again -> gen 2
        snap2 = await _login_via_manager(manager)
        assert snap2.generation == 2
        assert snap2.state == SessionState.ACTIVE

        probes_before = _batch_probe_count(mock_state)
        # Stale 401 from gen 1 must be ignored without probing or expiring gen 2
        stale_result = await manager.handle_possible_expiry(request_generation=1)
        assert stale_result is False
        assert _batch_probe_count(mock_state) == probes_before
        assert manager.snapshot().state == SessionState.ACTIVE
        assert manager.snapshot().generation == 2
        assert manager.get_auth_context().generation == 2
    finally:
        bus.close()
        await client.aclose()


async def test_401_singleflight_probe_distinguishes_transient_vs_real_expiry(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    bus = EventBus()
    client, mock_state = _make_mock_client()
    manager = SessionManager(app_config, client, session_store, state_db, bus)
    try:
        snap = await _login_via_manager(manager)
        gen = snap.generation
        creds = manager.get_auth_context()

        callback_count = 0

        async def bad_callback() -> None:
            raise RuntimeError("listener bug must not block other callbacks")

        async def good_callback() -> None:
            nonlocal callback_count
            callback_count += 1

        manager.register_on_expired(bad_callback)
        manager.register_on_expired(good_callback)

        sub = bus.subscribe()

        # 1. Transient hiccup: upstream accepts probe -> returns False, stays ACTIVE
        probes_before_transient = _batch_probe_count(mock_state)
        transient_results = await asyncio.gather(
            *(manager.handle_possible_expiry(gen) for _ in range(4))
        )
        assert transient_results == [False, False, False, False]
        assert _batch_probe_count(mock_state) == probes_before_transient + 1
        assert manager.snapshot().state == SessionState.ACTIVE
        assert callback_count == 0

        # 2. Rate-limit error during probe does NOT falsely expire session
        mock_state.set_rate_limit_responses(1)
        rl_result = await manager.handle_possible_expiry(gen)
        assert rl_result is False
        assert manager.snapshot().state == SessionState.ACTIVE
        assert callback_count == 0

        # 3. Real expiry: concurrent calls run ONLY ONE probe, all return True
        mock_state.expire_current_session()
        probes_before_expiry = _batch_probe_count(mock_state)
        expiry_results = await asyncio.gather(
            *(manager.handle_possible_expiry(gen) for _ in range(5))
        )
        assert expiry_results == [True, True, True, True, True]
        assert _batch_probe_count(mock_state) == probes_before_expiry + 1
        assert manager.snapshot().state == SessionState.EXPIRED
        assert not session_store.path.exists()
        assert callback_count == 1

        # Verify auth_expired and session_updated events emitted without raw secrets
        events: list[AppEvent] = []
        for _ in range(2):
            events.append(await asyncio.wait_for(anext(sub), timeout=1.0))
        event_types = [e.type for e in events]
        assert "auth_expired" in event_types
        assert "session_updated" in event_types
        for ev in events:
            raw = ev.model_dump_json()
            assert creds.token not in raw
            assert creds.cookie_weu not in raw
            assert creds.cookie_jsessionid not in raw

        await sub.aclose()
    finally:
        bus.close()
        await client.aclose()


async def test_batch_change_marks_old_watch_items_stale(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    bus = EventBus()
    client, mock_state = _make_mock_client()
    manager = SessionManager(app_config, client, session_store, state_db, bus)
    try:
        old_item = state_db.upsert_watch_item(
            batch_code="batch-old",
            teaching_class_id="TC_OLD_001",
            course_name="旧批次课程",
            course_type_code="TJKC",
        )
        assert old_item.status == WatchStatus.WATCHING

        # Login discovers active batch 2026-2027-1-ROUND2 -> marks old item STALE_BATCH
        snap = await _login_via_manager(manager)
        assert snap.batch_code == "2026-2027-1-ROUND2"
        assert snap.stale_batch_count == 1
        refreshed_old = state_db.get_watch_item(old_item.id)
        assert refreshed_old is not None
        assert refreshed_old.status == WatchStatus.STALE_BATCH

        # Add a watch item under current batch
        round2_item = state_db.upsert_watch_item(
            batch_code="2026-2027-1-ROUND2",
            teaching_class_id="TC_TJKC_001",
            course_name="数据结构与算法",
            course_type_code="TJKC",
        )

        # Selecting an unknown batch raises BatchNotFoundError
        with pytest.raises(BatchNotFoundError):
            await manager.select_batch("NON_EXISTENT_BATCH")

        # Selecting another known batch confirms via xklcqr.do, persists, and marks mismatch
        sub = bus.subscribe()
        snap_switched = await manager.select_batch("2026-2027-1-ROUND1")
        assert snap_switched.batch_code == "2026-2027-1-ROUND1"
        assert snap_switched.batch_name == "2026秋季第一轮选课（已结束）"
        assert snap_switched.stale_batch_count == 2
        assert ("2026-2027-1-ROUND1", "2023100001") in mock_state.confirmed_batches

        refreshed_r2 = state_db.get_watch_item(round2_item.id)
        assert refreshed_r2 is not None
        assert refreshed_r2.status == WatchStatus.STALE_BATCH

        stored = session_store.load()
        assert stored is not None
        assert stored.batch_code == "2026-2027-1-ROUND1"

        ev = await asyncio.wait_for(anext(sub), timeout=1.0)
        assert ev.type == "session_updated"
        assert ev.payload["batch_code"] == "2026-2027-1-ROUND1"

        # Selecting a newly opened upstream batch triggers list_batches refresh
        mock_state.switch_active_batch("2026-2027-1-ROUND3", "2026秋季第三轮补选")
        snap_round3 = await manager.select_batch("2026-2027-1-ROUND3")
        assert snap_round3.batch_code == "2026-2027-1-ROUND3"
        assert snap_round3.batch_name == "2026秋季第三轮补选"
        assert ("2026-2027-1-ROUND3", "2023100001") in mock_state.confirmed_batches

        await sub.aclose()
    finally:
        bus.close()
        await client.aclose()


async def test_heartbeat_only_probes_when_idle_and_pauses_on_expiry(
    tmp_data_dir: Path,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    now = [100.0]
    cfg = AppConfig(data_dir=tmp_data_dir, mock=True, heartbeat_interval_sec=0.03)
    bus = EventBus()
    client, mock_state = _make_mock_client()
    manager = SessionManager(
        config=cfg,
        client=client,
        session_store=session_store,
        db=state_db,
        event_bus=bus,
        clock=lambda: now[0],
        heartbeat_idle_threshold_sec=55.0,
    )
    try:
        expired_signal = asyncio.Event()
        expired_calls = 0

        async def on_expired() -> None:
            nonlocal expired_calls
            expired_calls += 1
            expired_signal.set()

        manager.register_on_expired(on_expired)
        await _login_via_manager(manager)

        probes_after_login = _batch_probe_count(mock_state)
        manager.start_heartbeat()

        # Recent activity (idle 20s < 55s): heartbeat must NOT probe
        now[0] = 120.0
        await asyncio.sleep(0.12)
        assert _batch_probe_count(mock_state) == probes_after_login
        assert manager.snapshot().state == SessionState.ACTIVE

        # Idle >= 55s while session valid: heartbeat probes once and refreshes activity
        now[0] = 160.0
        for _ in range(30):
            if _batch_probe_count(mock_state) > probes_after_login:
                break
            await asyncio.sleep(0.02)
        probes_after_keepalive = _batch_probe_count(mock_state)
        assert probes_after_keepalive == probes_after_login + 1
        assert manager.snapshot().state == SessionState.ACTIVE

        # Still below 55s since 160.0: no extra probes
        now[0] = 190.0
        await asyncio.sleep(0.1)
        assert _batch_probe_count(mock_state) == probes_after_keepalive

        # Expire session upstream and advance clock past idle threshold
        mock_state.expire_current_session()
        now[0] = 225.0
        await asyncio.wait_for(expired_signal.wait(), timeout=2.0)

        assert expired_calls == 1
        assert manager.snapshot().state == SessionState.EXPIRED
    finally:
        await manager.stop_heartbeat()
        bus.close()
        await client.aclose()


async def test_event_bus_bounded_queue_drops_oldest_and_closes_cleanly() -> None:
    bus = EventBus()

    async def _accept_notifier(notifier: Notifier) -> None:
        await notifier.notify(
            AppEvent(type="ping", ts="2026-09-01T00:00:00+00:00", payload={"n": 0})
        )

    async with bus.subscribe() as ctx_sub:
        assert bus.subscriber_count == 1
        bus.publish_event("hello", {"ok": True})
        first = await asyncio.wait_for(anext(ctx_sub), timeout=1.0)
        assert first.type == "hello"
    assert bus.subscriber_count == 0

    sub = bus.subscribe()
    assert bus.subscriber_count == 1

    # Publish 150 events (0..149) without draining -> must never block, keeps newest 100 (50..149)
    await _accept_notifier(bus)
    for i in range(1, 150):
        bus.publish_event("tick", {"n": i})

    received: list[int] = []
    for _ in range(100):
        ev = await asyncio.wait_for(anext(sub), timeout=1.0)
        received.append(int(ev.payload["n"]))

    assert len(received) == 100
    assert received == list(range(50, 150))

    # Background reader waiting for next event exits promptly when bus.close() is called
    tail_events: list[AppEvent] = []

    async def _drain_until_close() -> None:
        async for ev in sub:
            tail_events.append(ev)

    reader_task = asyncio.create_task(_drain_until_close())
    await asyncio.sleep(0.02)
    bus.close()
    await asyncio.wait_for(reader_task, timeout=1.0)

    assert tail_events == []
    assert bus.subscriber_count == 0
    assert bus.is_closed is True

    # New subscription after close finishes immediately
    late_events = [ev async for ev in bus.subscribe()]
    assert late_events == []

    # Type check helper usage for Any payload compatibility
    extra_payload: dict[str, Any] = {"ok": True}
    late_ev = bus.publish_event("ignored", extra_payload)
    assert late_ev.type == "ignored"


async def test_on_expired_callback_runs_outside_probe_lock_without_deadlock(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    bus = EventBus()
    client, mock_state = _make_mock_client()
    manager = SessionManager(app_config, client, session_store, state_db, bus)
    try:
        snap = await _login_via_manager(manager)
        gen = snap.generation
        mock_state.expire_current_session()

        callback_started = asyncio.Event()
        worker_done = asyncio.Event()
        probe_lock_was_free = False
        worker_result: bool | None = None

        async def on_expired_pause_monitor() -> None:
            nonlocal probe_lock_was_free
            probe_lock_was_free = not manager._expiry_probe_lock.locked()
            callback_started.set()
            # Simulates CourseMonitor.pause() waiting on an in-flight monitor worker task
            await asyncio.wait_for(worker_done.wait(), timeout=1.0)

        manager.register_on_expired(on_expired_pause_monitor)

        async def monitor_worker() -> None:
            nonlocal worker_result
            await callback_started.wait()
            # Worker concurrently reports expiry and acquires probe lock if needed
            worker_result = await manager.handle_possible_expiry(gen)
            async with manager._expiry_probe_lock:
                pass
            worker_done.set()

        worker_task = asyncio.create_task(monitor_worker())
        probe_result = await asyncio.wait_for(
            manager.handle_possible_expiry(gen),
            timeout=1.5,
        )
        await asyncio.wait_for(worker_task, timeout=1.5)

        assert probe_lock_was_free is True
        assert probe_result is True
        assert worker_result is True
        assert manager.snapshot().state == SessionState.EXPIRED
    finally:
        bus.close()
        await client.aclose()


async def test_late_handle_possible_expiry_for_already_expired_generation_returns_true(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    bus = EventBus()
    client, mock_state = _make_mock_client()
    manager = SessionManager(app_config, client, session_store, state_db, bus)
    try:
        # Before any login (gen 0, LOGGED_OUT), returns False
        assert await manager.handle_possible_expiry(0) is False

        callback_count = 0

        async def on_expired() -> None:
            nonlocal callback_count
            callback_count += 1

        manager.register_on_expired(on_expired)

        snap = await _login_via_manager(manager)
        gen = snap.generation
        mock_state.expire_current_session()

        assert await manager.handle_possible_expiry(gen) is True
        assert callback_count == 1
        probes_after_first = _batch_probe_count(mock_state)

        # Sequential late-arriving request from the same expired generation returns True
        # immediately without re-probing upstream or re-invoking on_expired callbacks.
        assert await manager.handle_possible_expiry(gen) is True
        assert _batch_probe_count(mock_state) == probes_after_first
        assert callback_count == 1

        # Different generation still fenced -> False
        assert await manager.handle_possible_expiry(gen + 1) is False
        assert await manager.handle_possible_expiry(0) is False
    finally:
        bus.close()
        await client.aclose()


async def test_restore_from_disk_handles_mismatch_empty_student_and_closed_batch(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    client, mock_state = _make_mock_client()
    bus1 = EventBus()
    bus2 = EventBus()
    bus3 = EventBus()
    bus4 = EventBus()
    try:
        # 1. base_url mismatch -> EXPIRED, preserves session.json, zero upstream probes
        session_store.save(
            StoredSession(
                student_code="2023100001",
                token="tok-other-origin",
                cookies={"_WEU": "w1", "JSESSIONID": "j1"},
                batch_code="2026-2027-1-ROUND2",
                batch_name="第二轮",
                base_url="https://xk.other.example.edu.cn",
            )
        )
        probes_before = _batch_probe_count(mock_state)
        m_mismatch = SessionManager(app_config, client, session_store, state_db, bus1)
        snap_mismatch = await m_mismatch.restore_from_disk()
        assert snap_mismatch.state == SessionState.EXPIRED
        assert snap_mismatch.student_code == "2023100001"
        assert session_store.path.exists()
        assert _batch_probe_count(mock_state) == probes_before
        assert await m_mismatch.handle_possible_expiry(0) is False

        # 2. Empty / whitespace student_code -> EXPIRED & clears session.json without probing
        session_store.save(
            StoredSession(
                student_code="   ",
                token="tok-incomplete",
                cookies={"_WEU": "w1"},
                base_url=MOCK_BASE_URL,
            )
        )
        m_empty = SessionManager(app_config, client, session_store, state_db, bus2)
        snap_empty = await m_empty.restore_from_disk()
        assert snap_empty.state == SessionState.EXPIRED
        assert not session_store.path.exists()
        assert _batch_probe_count(mock_state) == probes_before

        # 3. Closed stored batch switches to newly opened round & marks stale watch items
        m_login = SessionManager(app_config, client, session_store, state_db, bus3)
        snap_login = await _login_via_manager(m_login)
        assert snap_login.batch_code == "2026-2027-1-ROUND2"

        old_watch = state_db.upsert_watch_item(
            batch_code="2026-2027-1-ROUND2",
            teaching_class_id="TC_TJKC_001",
            course_name="数据结构与算法",
            course_type_code="TJKC",
        )
        assert old_watch.status == WatchStatus.WATCHING

        # Upstream closes ROUND2 and opens ROUND3 while app is down
        mock_state.switch_active_batch("2026-2027-1-ROUND3", "2026秋季第三轮补选")

        m_restored = SessionManager(app_config, client, session_store, state_db, bus4)
        snap_restored = await m_restored.restore_from_disk()
        assert snap_restored.state == SessionState.ACTIVE
        assert snap_restored.batch_code == "2026-2027-1-ROUND3"
        assert snap_restored.batch_name == "2026秋季第三轮补选"
        assert snap_restored.stale_batch_count == 1
        assert ("2026-2027-1-ROUND3", "2023100001") in mock_state.confirmed_batches

        refreshed_watch = state_db.get_watch_item(old_watch.id)
        assert refreshed_watch is not None
        assert refreshed_watch.status == WatchStatus.STALE_BATCH

        persisted = session_store.load()
        assert persisted is not None
        assert persisted.batch_code == "2026-2027-1-ROUND3"
    finally:
        for b in (bus1, bus2, bus3, bus4):
            b.close()
        await client.aclose()


async def test_failed_login_consumes_challenge_and_leaks_zero_password(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    bus = EventBus()
    client, _ = _make_mock_client()
    manager = SessionManager(app_config, client, session_store, state_db, bus)
    try:
        challenge_id, _ = await manager.start_captcha()
        secret_pwd = "LeakCheck#Pwd!77"

        with pytest.raises(YnuProtocolError) as exc_info:
            await manager.submit_login(
                challenge_id=challenge_id,
                student_code="2023100001",
                password=secret_pwd,
                verify_code="9999",
            )
        assert secret_pwd not in str(exc_info.value)
        assert manager.snapshot().state == SessionState.LOGGED_OUT
        assert not session_store.path.exists()

        # Challenge was consumed atomically on first attempt (single-use)
        with pytest.raises(ChallengeInvalidError):
            await manager.submit_login(
                challenge_id=challenge_id,
                student_code="2023100001",
                password=secret_pwd,
                verify_code="1234",
            )

        for entry in state_db.list_logs(limit=20):
            assert secret_pwd not in f"{entry.message} {entry.details_json}"
    finally:
        bus.close()
        await client.aclose()


async def test_stale_401_after_logout_leaves_logged_out(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    bus = EventBus()
    client, mock_state = _make_mock_client()
    manager = SessionManager(app_config, client, session_store, state_db, bus)
    try:
        snap = await _login_via_manager(manager)
        old_gen = snap.generation
        logout_snap = await manager.logout()
        assert logout_snap.state == SessionState.LOGGED_OUT
        assert logout_snap.generation == old_gen + 1

        probes_before = _batch_probe_count(mock_state)
        assert await manager.handle_possible_expiry(old_gen) is False
        assert await manager.handle_possible_expiry(logout_snap.generation) is False
        assert _batch_probe_count(mock_state) == probes_before
        assert manager.snapshot().state == SessionState.LOGGED_OUT
    finally:
        bus.close()
        await client.aclose()


async def test_select_batch_routes_auth_expiry_through_handle_possible_expiry(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    bus = EventBus()
    client, mock_state = _make_mock_client()
    manager = SessionManager(app_config, client, session_store, state_db, bus)
    try:
        await _login_via_manager(manager)
        expired_calls = 0

        async def on_expired() -> None:
            nonlocal expired_calls
            expired_calls += 1

        manager.register_on_expired(on_expired)
        sub = bus.subscribe()

        mock_state.expire_current_session()
        with pytest.raises(AuthExpiredSignal):
            await manager.select_batch("2026-2027-1-ROUND1")

        assert manager.snapshot().state == SessionState.EXPIRED
        assert not session_store.path.exists()
        assert expired_calls == 1

        events = [
            await asyncio.wait_for(anext(sub), timeout=1.0),
            await asyncio.wait_for(anext(sub), timeout=1.0),
        ]
        assert {ev.type for ev in events} == {"auth_expired", "session_updated"}
        await sub.aclose()
    finally:
        bus.close()
        await client.aclose()


async def test_heartbeat_derives_idle_threshold_and_sleeps_remaining_delta(
    tmp_data_dir: Path,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    bus = EventBus()
    client, _ = _make_mock_client()
    try:
        now = [500.0]

        cfg_60 = AppConfig(data_dir=tmp_data_dir, mock=True, heartbeat_interval_sec=60.0)
        m_60 = SessionManager(cfg_60, client, session_store, state_db, bus, clock=lambda: now[0])
        assert m_60.heartbeat_idle_threshold_sec == pytest.approx(55.0)

        cfg_30 = AppConfig(data_dir=tmp_data_dir, mock=True, heartbeat_interval_sec=30.0)
        m_30 = SessionManager(cfg_30, client, session_store, state_db, bus, clock=lambda: now[0])
        assert m_30.heartbeat_idle_threshold_sec == pytest.approx(25.0)

        cfg_5 = AppConfig(data_dir=tmp_data_dir, mock=True, heartbeat_interval_sec=5.0)
        m_5 = SessionManager(cfg_5, client, session_store, state_db, bus, clock=lambda: now[0])
        assert m_5.heartbeat_idle_threshold_sec == pytest.approx(4.5)

        # Verify remaining-delta sleep when partially idle instead of sleeping a full interval
        await _login_via_manager(m_30)
        now[0] = 515.0  # 15s idle out of 25s threshold -> 10s remaining (< 30s interval)
        assert m_30._next_heartbeat_sleep_sec() == pytest.approx(10.0)

        now[0] = 524.0  # 24s idle -> 1s remaining
        assert m_30._next_heartbeat_sleep_sec() == pytest.approx(1.0)
    finally:
        bus.close()
        await client.aclose()


async def test_event_bus_multi_subscriber_fanout_and_cancelled_reader_unsubscribe() -> None:
    bus = EventBus(max_queue_size=5)
    try:
        fast_sub = bus.subscribe()
        slow_sub = bus.subscribe()
        cancelled_sub = bus.subscribe()
        assert bus.subscriber_count == 3

        # Start a reader waiting on cancelled_sub, then cancel it externally
        async def _waiting_reader() -> None:
            async for _ in cancelled_sub:
                pass

        reader_task = asyncio.create_task(_waiting_reader())
        await asyncio.sleep(0.02)
        reader_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader_task
        assert bus.subscriber_count == 2

        # Fan out 8 events while consuming fast_sub immediately and delaying slow_sub
        fast_received: list[int] = []
        for i in range(8):
            bus.publish_event("multi", {"i": i})
            ev = await asyncio.wait_for(anext(fast_sub), timeout=1.0)
            fast_received.append(int(ev.payload["i"]))

        assert fast_received == list(range(8))

        # Slow subscriber only retained newest 5 events without blocking fast subscriber
        slow_received: list[int] = []
        for _ in range(5):
            ev = await asyncio.wait_for(anext(slow_sub), timeout=1.0)
            slow_received.append(int(ev.payload["i"]))
        assert slow_received == [3, 4, 5, 6, 7]

        await fast_sub.aclose()
        await slow_sub.aclose()
        assert bus.subscriber_count == 0
    finally:
        bus.close()


async def test_heartbeat_respects_skip_guard_and_acquires_rate_limiter(
    tmp_data_dir: Path,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    now = [100.0]
    acquires: list[Priority] = []

    class _TrackingRateLimiter(RateLimiter):
        def __init__(self) -> None:
            super().__init__(
                poll_interval_min_sec=10.0,
                poll_interval_max_sec=18.0,
                min_request_gap_sec=2.0,
                clock=lambda: now[0],
                sleeper=self._fake_sleep,
            )

        async def _fake_sleep(self, seconds: float) -> None:
            now[0] += seconds
            await asyncio.sleep(0)

        async def acquire(
            self,
            priority: Priority = "monitor",
            cancel_event: asyncio.Event | None = None,
        ) -> None:
            await super().acquire(priority=priority, cancel_event=cancel_event)
            acquires.append(priority)

    cfg = AppConfig(data_dir=tmp_data_dir, mock=True, heartbeat_interval_sec=60.0)
    bus = EventBus()
    client, mock_state = _make_mock_client()
    limiter = _TrackingRateLimiter()
    skip_primary = [True]
    skip_secondary = [False]

    manager = SessionManager(
        config=cfg,
        client=client,
        session_store=session_store,
        db=state_db,
        event_bus=bus,
        clock=lambda: now[0],
        heartbeat_idle_threshold_sec=55.0,
        rate_limiter=limiter,
        should_skip_heartbeat=lambda: skip_primary[0],
    )
    manager.register_heartbeat_guard(lambda: skip_secondary[0])

    try:
        await _login_via_manager(manager)
        probes_after_login = _batch_probe_count(mock_state)

        # Idle >= 55s, but primary guard is True -> must skip without acquiring or probing.
        now[0] = 170.0
        await manager._heartbeat_tick()
        assert _batch_probe_count(mock_state) == probes_after_login
        assert acquires == []

        # Primary guard False, secondary registered guard True -> must still skip.
        skip_primary[0] = False
        skip_secondary[0] = True
        await manager._heartbeat_tick()
        assert _batch_probe_count(mock_state) == probes_after_login
        assert acquires == []

        # Both guards False -> acquires RateLimiter("monitor"), probes once, records success.
        skip_secondary[0] = False
        limiter.record_rate_limit()
        assert limiter.consecutive_rate_limits == 1
        await manager._heartbeat_tick()
        assert acquires == ["monitor"]
        assert _batch_probe_count(mock_state) == probes_after_login + 1
        assert limiter.consecutive_rate_limits == 0

        # When heartbeat probe receives WAF 403 -> RateLimiter records rate limit!
        mock_state.set_rate_limit_responses(1)
        now[0] = 240.0
        await manager._heartbeat_tick()
        assert acquires == ["monitor", "monitor"]
        assert limiter.consecutive_rate_limits == 1
    finally:
        await manager.stop_heartbeat()
        bus.close()
        await client.aclose()
