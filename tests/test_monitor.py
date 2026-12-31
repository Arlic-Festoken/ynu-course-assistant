from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from pydantic import ValidationError

from ynu_course_assistant.config import AppConfig
from ynu_course_assistant.engine import (
    AppEvent,
    CourseMonitor,
    EventBus,
    EventSubscription,
    MonitorSnapshot,
    MonitorStartError,
    MonitorState,
    RateLimiter,
    SessionManager,
    SessionSnapshot,
    SessionState,
    parse_batch_datetime,
)
from ynu_course_assistant.engine.rate_limiter import SERVER_ERROR_MAX_OUTAGE_FAILURES
from ynu_course_assistant.mock_server import (
    MockCourseRecord,
    MockYnuState,
    create_mock_ynu_app,
)
from ynu_course_assistant.protocol import (
    AuthContext,
    AuthExpiredSignal,
    CourseSearchPage,
    CourseType,
    RateLimitSignal,
    SelectedCourse,
    UpstreamHttpError,
    YnuApiClient,
)
from ynu_course_assistant.storage.db import StateDB, WatchStatus
from ynu_course_assistant.storage.session_store import SessionStore

MOCK_BASE_URL = "http://mock.ynu.local"


class FakeClock:
    """Deterministic monotonic clock + instant sleeper for fast paced tests."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += max(0.0, seconds)
        await asyncio.sleep(0)


def _make_mock_client() -> tuple[YnuApiClient, MockYnuState]:
    app, state = create_mock_ynu_app()
    transport = httpx.ASGITransport(app=app)
    client = YnuApiClient(
        base_url=MOCK_BASE_URL,
        verify_tls=False,
        transport=transport,
    )
    return client, state


async def _login(
    session_manager: SessionManager,
    *,
    student_code: str = "2023100001",
    password: str = "SuperSecret#Pass99",
    verify_code: str = "1234",
) -> SessionSnapshot:
    challenge_id, _ = await session_manager.start_captcha()
    return await session_manager.submit_login(
        challenge_id=challenge_id,
        student_code=student_code,
        password=password,
        verify_code=verify_code,
    )


async def _drain_sub(sub: EventSubscription) -> list[AppEvent]:
    """Drain all currently buffered events from an EventSubscription and close it."""
    events: list[AppEvent] = []
    while True:
        try:
            events.append(await asyncio.wait_for(anext(sub), timeout=0.01))
        except (TimeoutError, StopAsyncIteration):
            break
    await sub.aclose()
    return events


def _count_path(state: MockYnuState, suffix: str) -> int:
    return sum(1 for req in state.recorded_requests if req["path"].endswith(suffix))


async def _build_stack(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
    *,
    clock: FakeClock | None = None,
    monitor_sleeper: Callable[[float], Awaitable[None]] | None = None,
    verify_max_attempts: int = 3,
    verify_interval_sec: float = 1.5,
    max_query_pages: int = 3,
    heartbeat_idle_threshold_sec: float = 0.0,
) -> tuple[
    YnuApiClient,
    MockYnuState,
    EventBus,
    SessionManager,
    RateLimiter,
    CourseMonitor,
    FakeClock,
]:
    fake_clock = clock or FakeClock()
    client, mock_state = _make_mock_client()
    bus = EventBus()
    session_manager = SessionManager(
        config=app_config,
        client=client,
        session_store=session_store,
        db=state_db,
        event_bus=bus,
        clock=fake_clock,
        heartbeat_idle_threshold_sec=heartbeat_idle_threshold_sec,
    )
    rate_limiter = RateLimiter(
        poll_interval_min_sec=app_config.poll_interval_min_sec,
        poll_interval_max_sec=app_config.poll_interval_max_sec,
        min_request_gap_sec=app_config.min_request_gap_sec,
        clock=fake_clock,
        sleeper=fake_clock.sleep,
        rng=lambda lo, _hi: lo,
    )
    monitor = CourseMonitor(
        config=app_config,
        db=state_db,
        client=client,
        session_manager=session_manager,
        rate_limiter=rate_limiter,
        event_bus=bus,
        verify_max_attempts=verify_max_attempts,
        verify_interval_sec=verify_interval_sec,
        max_query_pages=max_query_pages,
        sleeper=monitor_sleeper if monitor_sleeper is not None else fake_clock.sleep,
        clock=fake_clock,
    )
    return client, mock_state, bus, session_manager, rate_limiter, monitor, fake_clock


async def test_monitor_deduplicates_queries_and_paginates_when_target_on_page_2(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    client, mock_state, bus, session_manager, _rate_limiter, monitor, _clock = await _build_stack(
        app_config,
        state_db,
        session_store,
        max_query_pages=3,
    )
    try:
        snap = await _login(session_manager)
        batch_code = snap.batch_code

        # Make both CS101 teaching classes full so no selection is triggered during dedup check.
        mock_state.courses["TC_TJKC_001"].selected_count = 60
        mock_state.courses["TC_TJKC_001"].is_full = True
        mock_state.courses["TC_TJKC_002"].selected_count = 60
        mock_state.courses["TC_TJKC_002"].is_full = True

        # Add 2 WATCHING items sharing the exact same (TJKC, CS101) query key.
        item1 = state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_TJKC_001",
            course_number="CS101",
            course_name="数据结构与算法",
            teacher_name="张伟",
            course_type_code="TJKC",
        )
        item2 = state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_TJKC_002",
            course_number="CS101",
            course_name="数据结构与算法",
            teacher_name="李娜",
            course_type_code="TJKC",
        )

        mock_state.recorded_requests.clear()
        await monitor.run_one_cycle()

        rec_reqs = [
            req
            for req in mock_state.recorded_requests
            if req["path"].endswith("/elective/recommendedCourse.do")
        ]
        assert len(rec_reqs) == 1
        qs = json.loads(rec_reqs[0]["form"]["querySetting"])
        assert qs["pageNumber"] == "0"
        assert qs["pageSize"] == "500"
        assert qs["data"]["queryContent"] == "CS101"

        refreshed1 = state_db.get_watch_item(item1.id)
        refreshed2 = state_db.get_watch_item(item2.id)
        assert refreshed1 is not None and refreshed1.last_remain == 0
        assert refreshed1.last_capacity == 60
        assert refreshed1.last_checked_at is not None
        assert refreshed2 is not None and refreshed2.last_remain == 0
        assert refreshed2.last_capacity == 60

        # Part 2: Multi-page fallback when target is on page 1 (total_count > len(page0)).
        # Add 505 public courses matching query "分页测试课", with target at index 502 (page 1).
        for idx in range(505):
            tc_id = f"TC_PAGE_{idx:04d}"
            mock_state.courses[tc_id] = MockCourseRecord(
                teaching_class_id=tc_id,
                course_number=f"PAGETEST_{idx:04d}",
                course_name=f"分页测试课{idx:04d}",
                teacher_name="王老师",
                course_type_code="XGXK",
                course_type_name="通识教育选修（素选）",
                capacity=40,
                selected_count=40,
                is_full=True,
            )

        # Watch target on page 1 using course_name fallback (empty course_number)
        page2_target = state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_PAGE_0502",
            course_number="",
            course_name="分页测试课",
            teacher_name="王老师",
            course_type_code="XGXK",
        )
        # Mark earlier CS101 items removed so we isolate pagination cleanly
        state_db.update_watch_status(item1.id, WatchStatus.REMOVED)
        state_db.update_watch_status(item2.id, WatchStatus.REMOVED)

        mock_state.recorded_requests.clear()
        await monitor.run_one_cycle()

        pub_reqs = [
            req
            for req in mock_state.recorded_requests
            if req["path"].endswith("/elective/publicCourse.do")
        ]
        assert len(pub_reqs) == 2
        pages_requested = [
            json.loads(req["form"]["querySetting"])["pageNumber"] for req in pub_reqs
        ]
        assert pages_requested == ["0", "1"]

        refreshed_p2 = state_db.get_watch_item(page2_target.id)
        assert refreshed_p2 is not None
        assert refreshed_p2.last_remain == 0
        assert refreshed_p2.last_capacity == 40
        assert refreshed_p2.last_checked_at is not None

        # Part 3: Missing target with huge total_count stops after max_query_pages=3.
        for idx in range(505, 1600):
            tc_id = f"TC_PAGE_{idx:04d}"
            mock_state.courses[tc_id] = MockCourseRecord(
                teaching_class_id=tc_id,
                course_number=f"PAGETEST_{idx:04d}",
                course_name=f"分页测试课{idx:04d}",
                teacher_name="王老师",
                course_type_code="XGXK",
                course_type_name="通识教育选修（素选）",
                capacity=40,
                selected_count=40,
                is_full=True,
            )

        state_db.update_watch_status(page2_target.id, WatchStatus.REMOVED)
        state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_PAGE_NONEXISTENT",
            course_number="",
            course_name="分页测试课",
            teacher_name="王老师",
            course_type_code="XGXK",
        )

        mock_state.recorded_requests.clear()
        await monitor.run_one_cycle()

        capped_reqs = [
            req
            for req in mock_state.recorded_requests
            if req["path"].endswith("/elective/publicCourse.do")
        ]
        assert len(capped_reqs) == 3
        assert [
            json.loads(req["form"]["querySetting"])["pageNumber"] for req in capped_reqs
        ] == ["0", "1", "2"]
    finally:
        await monitor.shutdown()
        bus.close()
        await client.aclose()


async def test_monitor_confirms_via_course_result_and_retires_conflict_group(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    client, mock_state, bus, session_manager, _rate_limiter, monitor, _clock = await _build_stack(
        app_config,
        state_db,
        session_store,
    )
    try:
        snap = await _login(session_manager)
        batch_code = snap.batch_code
        creds = session_manager.get_auth_context()

        # Part 1: 2 courses in conflict_group_id="g1" across DIFFERENT query groups.
        # Release a seat on course A (TJKC) AND also release a seat on course B (FANKC)
        # to prove B is retired and NEVER queried or selected after A confirms!
        mock_state.release_seat("TC_TJKC_001", seats=1)
        mock_state.release_seat("TC_FANKC_001", seats=1)

        item_a = state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_TJKC_001",
            course_number="CS101",
            course_name="数据结构与算法",
            teacher_name="张伟",
            course_type_code="TJKC",
            conflict_group_id="g1",
        )
        item_b = state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_FANKC_001",
            course_number="SE301",
            course_name="软件工程导论",
            teacher_name="赵敏",
            course_type_code="FANKC",
            conflict_group_id="g1",
        )

        sub = bus.subscribe()
        mock_state.recorded_requests.clear()

        await monitor.run_one_cycle()
        received = await _drain_sub(sub)

        rec_a = state_db.get_watch_item(item_a.id)
        rec_b = state_db.get_watch_item(item_b.id)
        assert rec_a is not None
        assert rec_b is not None
        assert rec_a.status == WatchStatus.CONFIRMED
        assert rec_a.confirmed_at is not None
        assert rec_b.status == WatchStatus.RETIRED_BY_CONFLICT

        mon_snap = monitor.snapshot()
        assert mon_snap.state == MonitorState.IDLE
        assert mon_snap.pause_reason == "所有目标课程已处理完成"
        assert mon_snap.active_watch_count == 0
        assert mon_snap.confirmed_count == 1
        assert mon_snap.cycles_completed == 1

        # Verify volunteer.do was called ONLY for A (add-only operationType="1"),
        # courseResult.do was called to verify, and B's programCourse.do was NEVER queried!
        volunteer_reqs = [
            req for req in mock_state.recorded_requests if req["path"].endswith("/volunteer.do")
        ]
        assert len(volunteer_reqs) == 1
        add_param = json.loads(volunteer_reqs[0]["form"]["addParam"])
        assert add_param["data"]["teachingClassId"] == "TC_TJKC_001"
        assert add_param["data"]["operationType"] == "1"

        assert _count_path(mock_state, "/elective/courseResult.do") == 1
        assert _count_path(mock_state, "/elective/programCourse.do") == 0
        assert _count_path(mock_state, "deleteVolunteer.do") == 0

        # Verify EventBus emitted course_confirmed, watch_updated, and monitor_updated
        event_types = [ev.type for ev in received]
        assert "course_confirmed" in event_types
        assert "watch_updated" in event_types
        assert "monitor_updated" in event_types
        confirmed_ev = next(ev for ev in received if ev.type == "course_confirmed")
        assert confirmed_ev.payload["teaching_class_id"] == "TC_TJKC_001"
        assert confirmed_ev.payload["status"] == WatchStatus.CONFIRMED.value
        assert any(
            ev.type == "watch_updated"
            and ev.payload["teaching_class_id"] == "TC_FANKC_001"
            and ev.payload["status"] == WatchStatus.RETIRED_BY_CONFLICT.value
            for ev in received
        )

        # Verify ZERO credentials leaked into events, snapshot, or logs
        for secret_val in (creds.token, creds.cookie_weu, creds.cookie_jsessionid):
            assert secret_val not in mon_snap.model_dump_json()
            for ev in received:
                assert secret_val not in ev.model_dump_json()

        # Part 2: Same-query-group conflict retirement (both siblings in same query result
        # with open seats -> only winner is submitted; sibling retired immediately).
        mock_state.release_seat("TC_FANKC_001", seats=1)
        mock_state.release_seat("TC_FANKC_002", seats=1)
        state_db.update_watch_status(item_b.id, WatchStatus.REMOVED)
        same_a = state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_FANKC_001",
            course_number="SE301",
            course_name="软件工程导论",
            teacher_name="赵敏",
            course_type_code="FANKC",
            conflict_group_id="g2",
        )
        same_b = state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_FANKC_002",
            course_number="SE301",
            course_name="软件工程导论",
            teacher_name="钱学",
            course_type_code="FANKC",
            conflict_group_id="g2",
        )
        mock_state.recorded_requests.clear()
        await monitor.run_one_cycle()

        rec_same_a = state_db.get_watch_item(same_a.id)
        rec_same_b = state_db.get_watch_item(same_b.id)
        assert rec_same_a is not None and rec_same_a.status == WatchStatus.CONFIRMED
        assert rec_same_b is not None and rec_same_b.status == WatchStatus.RETIRED_BY_CONFLICT
        assert _count_path(mock_state, "/elective/volunteer.do") == 1
    finally:
        await monitor.shutdown()
        bus.close()
        await client.aclose()


async def test_ghost_seat_stays_watching_not_confirmed(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    client, mock_state, bus, session_manager, _rate_limiter, monitor, clock = await _build_stack(
        app_config,
        state_db,
        session_store,
        verify_max_attempts=3,
        verify_interval_sec=1.5,
    )
    try:
        snap = await _login(session_manager)
        batch_code = snap.batch_code

        # Mark TC_TJKC_001 as ghost seat: remain=1, volunteer.do says "选课成功",
        # but courseResult.do never includes it.
        mock_state.set_ghost_seat("TC_TJKC_001", enabled=True)
        item = state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_TJKC_001",
            course_number="CS101",
            course_name="数据结构与算法",
            teacher_name="张伟",
            course_type_code="TJKC",
        )

        sub = bus.subscribe()
        mock_state.recorded_requests.clear()
        clock.sleeps.clear()
        start_time = clock.now

        await monitor.run_one_cycle()
        received = await _drain_sub(sub)

        # Must probe courseResult.do 3 times and NEVER mark CONFIRMED
        assert _count_path(mock_state, "/elective/volunteer.do") == 1
        assert _count_path(mock_state, "/elective/courseResult.do") == 3
        assert clock.sleeps.count(1.5) == 2

        rec = state_db.get_watch_item(item.id)
        assert rec is not None
        assert rec.status == WatchStatus.WATCHING
        assert rec.confirmed_at is None
        assert "提交后核实未出现在已选列表" in rec.last_message

        # Must NOT emit course_confirmed; MUST emit watch_updated
        assert not any(ev.type == "course_confirmed" for ev in received)
        assert any(ev.type == "watch_updated" for ev in received)

        # Must record WARN audit log
        warn_logs = state_db.list_logs(limit=20, level="WARN")
        assert any(
            log.teaching_class_id == "TC_TJKC_001"
            and "提交后核实未出现在已选列表" in log.message
            for log in warn_logs
        )

        # Verify polite pacing: 5 total upstream requests (1 query + 1 select + 3 verifies)
        # => at least 4 intervals of >= 2.0s elapsed on fake clock!
        assert clock.now - start_time >= 8.0
    finally:
        await monitor.shutdown()
        bus.close()
        await client.aclose()


async def test_permanent_business_error_vs_already_enrolled(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    client, mock_state, bus, session_manager, _rate_limiter, monitor, _clock = await _build_stack(
        app_config,
        state_db,
        session_store,
    )
    try:
        snap = await _login(session_manager)
        batch_code = snap.batch_code

        # Case 1: Permanent rejection ("学分超限") and NOT in courseResult.do -> BLOCKED
        mock_state.release_seat("TC_TJKC_001", seats=1)
        mock_state.set_next_select_error("TC_TJKC_001", "学分超限，无法选课")
        item_blocked = state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_TJKC_001",
            course_number="CS101",
            course_name="数据结构与算法",
            teacher_name="张伟",
            course_type_code="TJKC",
        )

        # Case 2: Rejection saying "已选该课程" WHILE courseResult.do DOES include it -> CONFIRMED
        mock_state.release_seat("TC_FANKC_001", seats=1)
        mock_state.selected_courses.append(
            {
                "teachingClassID": "TC_FANKC_001",
                "courseName": "软件工程导论",
                "teacherName": "赵敏",
                "teachingPlace": "呈贡校区 力行楼1104 周二5-6节",
                "credit": "3.0",
                "courseTypeName": "主修课程",
                "campusName": "呈贡校区",
                "isConflict": "0",
                "conflictDesc": "",
            }
        )
        item_already = state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_FANKC_001",
            course_number="SE301",
            course_name="软件工程导论",
            teacher_name="赵敏",
            course_type_code="FANKC",
        )

        # Case 3: Transient full error ("人数已满") -> keeps WATCHING
        mock_state.release_seat("TC_XGXK_001", seats=1)
        mock_state.set_next_select_error("TC_XGXK_001", "人数已满，请稍后再试")
        item_transient = state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_XGXK_001",
            course_number="GE101",
            course_name="云南民族文化赏析",
            teacher_name="周琳",
            course_type_code="XGXK",
        )

        sub = bus.subscribe()
        mock_state.recorded_requests.clear()

        await monitor.run_one_cycle()
        received = await _drain_sub(sub)

        rec_blocked = state_db.get_watch_item(item_blocked.id)
        rec_already = state_db.get_watch_item(item_already.id)
        rec_transient = state_db.get_watch_item(item_transient.id)
        assert rec_blocked is not None
        assert rec_already is not None
        assert rec_transient is not None

        assert rec_blocked.status == WatchStatus.BLOCKED
        assert rec_blocked.last_message == "学分超限，无法选课"
        assert rec_already.status == WatchStatus.CONFIRMED
        assert rec_already.confirmed_at is not None
        assert rec_transient.status == WatchStatus.WATCHING

        # Each permanent rejection ran exactly 1 courseResult.do check (2 total)
        assert _count_path(mock_state, "/elective/courseResult.do") == 2
        assert any(
            ev.type == "course_confirmed"
            and ev.payload["teaching_class_id"] == "TC_FANKC_001"
            for ev in received
        )
        warn_logs = state_db.list_logs(limit=20, level="WARN")
        assert any(
            log.teaching_class_id == "TC_TJKC_001" and "学分超限" in log.message
            for log in warn_logs
        )

        # Case 4: Uncertain network timeout (status_code=None) after submit_selection POST
        # verifies via courseResult.do and confirms if actually enrolled.
        orig_submit = client.submit_selection

        async def _timeout_after_post(
            creds: AuthContext,
            *,
            student_code: str,
            campus: str,
            batch_code: str,
            teaching_class_id: str,
            course_type: CourseType,
        ) -> tuple[str, str]:
            await orig_submit(
                creds,
                student_code=student_code,
                campus=campus,
                batch_code=batch_code,
                teaching_class_id=teaching_class_id,
                course_type=course_type,
            )
            raise UpstreamHttpError(
                status_code=None,
                detail="Upstream request to /elective/volunteer.do failed: ReadTimeout",
            )

        client.submit_selection = _timeout_after_post  # type: ignore[method-assign]
        mock_state.recorded_requests.clear()
        await monitor.run_one_cycle()

        # Verify blocked item was NOT queried/hammered again!
        assert _count_path(mock_state, "/elective/recommendedCourse.do") == 0
        rec_transient_after = state_db.get_watch_item(item_transient.id)
        assert rec_transient_after is not None
        assert rec_transient_after.status == WatchStatus.CONFIRMED
        assert monitor.snapshot().state == MonitorState.IDLE
    finally:
        await monitor.shutdown()
        bus.close()
        await client.aclose()


async def test_monitor_pauses_on_confirmed_401_and_on_403_circuit_breaker(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    client, mock_state, bus, session_manager, rate_limiter, monitor, clock = await _build_stack(
        app_config,
        state_db,
        session_store,
        heartbeat_idle_threshold_sec=0.0,
    )
    try:
        snap = await _login(session_manager)
        batch_code = snap.batch_code

        # Keep course full so normal cycles stay WATCHING
        mock_state.courses["TC_TJKC_001"].selected_count = 60
        mock_state.courses["TC_TJKC_001"].is_full = True
        state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_TJKC_001",
            course_number="CS101",
            course_name="数据结构与算法",
            teacher_name="张伟",
            course_type_code="TJKC",
        )

        # 1. Expire session -> run_one_cycle -> PAUSED_AUTH_EXPIRED
        mock_state.expire_current_session()
        await monitor.run_one_cycle()
        assert session_manager.snapshot().state == SessionState.EXPIRED
        snap_401 = monitor.snapshot()
        assert snap_401.state == MonitorState.PAUSED_AUTH_EXPIRED
        assert "登录会话已过期" in snap_401.pause_reason

        # 2. Re-login, inject 3 consecutive 403 WAF responses -> PAUSED_RATE_LIMITED
        #    and NEVER triggers relogin / session expiry! Also verify backoff_until is set
        #    during backoff sleep and cleared afterwards.
        await _login(session_manager)
        assert session_manager.snapshot().state == SessionState.ACTIVE
        rate_limiter.reset_breaker()
        mock_state.set_rate_limit_responses(3)
        clock.sleeps.clear()

        sub = bus.subscribe()
        await monitor.run_one_cycle()
        events_rl1 = await _drain_sub(sub)
        assert rate_limiter.consecutive_rate_limits == 1
        assert monitor.snapshot().state != MonitorState.PAUSED_RATE_LIMITED
        assert 30.0 in clock.sleeps
        backoff_events = [
            ev
            for ev in events_rl1
            if ev.type == "monitor_updated" and ev.payload.get("backoff_until") is not None
        ]
        assert backoff_events
        datetime.fromisoformat(backoff_events[0].payload["backoff_until"])
        assert monitor.snapshot().backoff_until is None

        await monitor.run_one_cycle()
        assert rate_limiter.consecutive_rate_limits == 2
        assert monitor.snapshot().state != MonitorState.PAUSED_RATE_LIMITED
        assert 60.0 in clock.sleeps

        await monitor.run_one_cycle()
        assert rate_limiter.consecutive_rate_limits == 3
        snap_403 = monitor.snapshot()
        assert snap_403.state == MonitorState.PAUSED_RATE_LIMITED
        assert "限流/拒访" in snap_403.pause_reason
        assert snap_403.backoff_until is None
        # Session MUST remain ACTIVE (403 WAF must never trigger relogin/expiry)
        assert session_manager.snapshot().state == SessionState.ACTIVE

        # 3. Background heartbeat expiry callback pauses a RUNNING monitor cleanly without deadlock
        real_sleep_monitor = CourseMonitor(
            config=app_config,
            db=state_db,
            client=client,
            session_manager=session_manager,
            rate_limiter=rate_limiter,
            event_bus=bus,
            sleeper=asyncio.sleep,
            clock=clock,
        )
        try:
            running_snap = await real_sleep_monitor.start()
            assert running_snap.state == MonitorState.RUNNING

            # Wait briefly until cycle 1 completes and monitor is sleeping between cycles
            for _ in range(50):
                if real_sleep_monitor.snapshot().cycles_completed >= 1:
                    break
                await asyncio.sleep(0.01)
            assert real_sleep_monitor.snapshot().cycles_completed >= 1

            # Expire upstream session and run heartbeat tick -> must transition to
            # PAUSED_AUTH_EXPIRED immediately without deadlocking!
            mock_state.expire_current_session()
            await asyncio.wait_for(session_manager._heartbeat_tick(), timeout=2.0)

            assert session_manager.snapshot().state == SessionState.EXPIRED
            hb_snap = real_sleep_monitor.snapshot()
            assert hb_snap.state == MonitorState.PAUSED_AUTH_EXPIRED
            assert "登录会话已过期" in hb_snap.pause_reason

            await asyncio.wait_for(real_sleep_monitor.shutdown(), timeout=2.0)
        finally:
            await real_sleep_monitor.shutdown()

        # 4. Unconfirmed/stale AuthExpiredSignal does NOT pause the monitor
        await _login(session_manager)
        rate_limiter.reset_breaker()
        orig_query = client.query_courses
        await monitor.pause()  # Ensure clean paused/idle baseline before stale test
        stale_monitor = CourseMonitor(
            config=app_config,
            db=state_db,
            client=client,
            session_manager=session_manager,
            rate_limiter=rate_limiter,
            event_bus=bus,
            sleeper=clock.sleep,
            clock=clock,
        )

        async def _stale_401_once(
            creds: AuthContext,
            *,
            student_code: str,
            campus: str,
            batch_code: str,
            course_type: CourseType,
            query_content: str,
            page_number: int = 0,
            page_size: int = 50,
        ) -> CourseSearchPage:
            raise AuthExpiredSignal(generation=creds.generation - 1, detail="stale 401")

        client.query_courses = _stale_401_once  # type: ignore[method-assign]
        await stale_monitor.run_one_cycle()
        assert session_manager.snapshot().state == SessionState.ACTIVE
        assert stale_monitor.snapshot().state == MonitorState.IDLE
        warn_logs = state_db.list_logs(limit=10, level="WARN")
        assert any(log.event_type == "auth_expiry_unconfirmed" for log in warn_logs)
        await stale_monitor.shutdown()
        client.query_courses = orig_query  # type: ignore[method-assign]

        # 5. 5xx UpstreamHttpError enters WAITING_UPSTREAM low-frequency auto-recovery
        #    (never prematurely kills monitoring on a 5-failure campus crash), auto-recovers
        #    on healthy response, and only hard-pauses at SERVER_ERROR_MAX_OUTAGE_FAILURES.
        async def _always_502(
            creds: AuthContext,
            *,
            student_code: str,
            campus: str,
            batch_code: str,
            course_type: CourseType,
            query_content: str,
            page_number: int = 0,
            page_size: int = 50,
        ) -> CourseSearchPage:
            raise UpstreamHttpError(status_code=502, detail="Bad Gateway")

        client.query_courses = _always_502  # type: ignore[method-assign]
        clock.sleeps.clear()
        for expected_count in range(1, 6):
            await monitor.run_one_cycle()
            assert rate_limiter.consecutive_server_errors == expected_count
        rec_snap = monitor.snapshot()
        assert rec_snap.state == MonitorState.WAITING_UPSTREAM
        assert rec_snap.safety is not None
        assert rec_snap.safety.safety_level == "recovering"
        assert session_manager.snapshot().state == SessionState.ACTIVE
        assert any(12.0 <= s <= 18.0 for s in clock.sleeps)
        assert any(25.0 <= s <= 35.0 for s in clock.sleeps)

        # Once upstream recovers, monitor seamlessly returns to RUNNING & emits upstream_recovered
        rec_sub = bus.subscribe()
        client.query_courses = orig_query  # type: ignore[method-assign]
        await monitor.run_one_cycle()
        rec_events = await _drain_sub(rec_sub)
        assert rate_limiter.consecutive_server_errors == 0
        assert monitor.snapshot().state == MonitorState.RUNNING
        assert any(ev.type == "upstream_recovered" for ev in rec_events)

        # Sustained outage reaching SERVER_ERROR_MAX_OUTAGE_FAILURES pauses gracefully
        client.query_courses = _always_502  # type: ignore[method-assign]
        for _ in range(SERVER_ERROR_MAX_OUTAGE_FAILURES):
            await monitor.run_one_cycle()
        assert rate_limiter.consecutive_server_errors == SERVER_ERROR_MAX_OUTAGE_FAILURES
        assert monitor.snapshot().state == MonitorState.PAUSED_RATE_LIMITED
    finally:
        await monitor.shutdown()
        bus.close()
        await client.aclose()


async def test_monitor_start_validation_pause_resume_and_shutdown(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    clock = FakeClock()
    client, mock_state, bus, session_manager, rate_limiter, monitor, _clock = await _build_stack(
        app_config,
        state_db,
        session_store,
        clock=clock,
        monitor_sleeper=asyncio.sleep,
    )
    try:
        # Initial snapshot is IDLE and forbids extra fields
        init_snap = monitor.snapshot()
        assert init_snap.state == MonitorState.IDLE
        assert init_snap.active_watch_count == 0
        assert init_snap.confirmed_count == 0
        assert init_snap.cycles_completed == 0
        assert init_snap.next_poll_in_sec is None
        assert init_snap.backoff_until is None

        with pytest.raises(ValidationError):
            MonitorSnapshot.model_validate({**init_snap.model_dump(), "extra_field": 123})

        # pause() when IDLE stays IDLE
        idle_pause = await monitor.pause("闲置暂停")
        assert idle_pause.state == MonitorState.IDLE

        # start() when LOGGED_OUT raises MonitorStartError
        with pytest.raises(MonitorStartError):
            await monitor.start()

        # Login -> still 0 WATCHING items -> raises MonitorStartError
        login_snap = await _login(session_manager)
        with pytest.raises(MonitorStartError):
            await monitor.start()

        # Watch item for a DIFFERENT batch still raises MonitorStartError
        state_db.upsert_watch_item(
            batch_code="2025-2026-2-OLD",
            teaching_class_id="TC_OLD_001",
            course_number="OLD101",
            course_name="旧批次课程",
            teacher_name="旧老师",
            course_type_code="TJKC",
        )
        with pytest.raises(MonitorStartError):
            await monitor.start()

        # Add valid WATCHING item for active batch (full so loop stays RUNNING)
        mock_state.courses["TC_TJKC_001"].selected_count = 60
        mock_state.courses["TC_TJKC_001"].is_full = True
        state_db.upsert_watch_item(
            batch_code=login_snap.batch_code,
            teaching_class_id="TC_TJKC_001",
            course_number="CS101",
            course_name="数据结构与算法",
            teacher_name="张伟",
            course_type_code="TJKC",
        )

        # Trip rate limiter counter before start() to verify start() resets breaker
        rate_limiter.record_rate_limit()
        assert rate_limiter.consecutive_rate_limits == 1

        started = await monitor.start()
        assert started.state == MonitorState.RUNNING
        assert started.pause_reason == ""
        assert started.active_watch_count == 1
        assert rate_limiter.consecutive_rate_limits == 0

        # Wait for first cycle to complete and monitor to enter inter-cycle sleep
        for _ in range(50):
            if monitor.snapshot().cycles_completed >= 1:
                break
            await asyncio.sleep(0.01)
        sleeping_snap = monitor.snapshot()
        assert sleeping_snap.cycles_completed >= 1
        assert sleeping_snap.next_poll_in_sec is not None

        # Pause cleanly -> PAUSED_MANUAL
        paused = await asyncio.wait_for(monitor.pause("用户手动暂停"), timeout=2.0)
        assert paused.state == MonitorState.PAUSED_MANUAL
        assert paused.pause_reason == "用户手动暂停"
        assert paused.next_poll_in_sec is None
        assert paused.backoff_until is None

        # Resume cleanly -> RUNNING (also resets breaker)
        rate_limiter.record_rate_limit()
        resumed = await monitor.resume()
        assert resumed.state == MonitorState.RUNNING
        assert resumed.pause_reason == ""
        assert rate_limiter.consecutive_rate_limits == 0

        # Shutdown exits cleanly without raising
        await asyncio.wait_for(monitor.shutdown(), timeout=2.0)
        assert monitor.snapshot().state == MonitorState.IDLE
        # Repeated shutdown is a safe no-op
        await monitor.shutdown()
    finally:
        await monitor.shutdown()
        bus.close()
        await client.aclose()


async def test_nested_multipage_pagination_uses_raw_row_count(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    """Nested TJKC/FANKC pages return more flattened tcList items than parent dataList rows."""
    client, mock_state, bus, session_manager, _rate_limiter, monitor, _clock = await _build_stack(
        app_config,
        state_db,
        session_store,
        max_query_pages=3,
    )
    try:
        snap = await _login(session_manager)
        batch_code = snap.batch_code

        # Populate 505 distinct parent courses under TJKC, each with 2 sections (1010 items total).
        # Page 0 returns raw_row_count=500 (1000 flattened items) against total_count=505.
        for idx in range(505):
            for suffix in ("A", "B"):
                tc_id = f"TC_NESTED_{idx:04d}_{suffix}"
                is_target = idx == 503 and suffix == "B"
                mock_state.courses[tc_id] = MockCourseRecord(
                    teaching_class_id=tc_id,
                    course_number=f"NEST_{idx:04d}",
                    course_name="嵌套分页课程",
                    teacher_name=f"教师{suffix}",
                    course_type_code="TJKC",
                    course_type_name="推荐课程",
                    capacity=40,
                    selected_count=39 if is_target else 40,
                    is_full=not is_target,
                )

        # Verify YnuApiClient.query_courses populates raw_row_count=500 while len(items)=1000
        creds = session_manager.get_auth_context()
        direct_page0 = await client.query_courses(
            creds,
            student_code=snap.student_code,
            campus=snap.campus,
            batch_code=batch_code,
            course_type=CourseType.RECOMMEND,
            query_content="嵌套分页课程",
            page_number=0,
            page_size=500,
        )
        assert direct_page0.raw_row_count == 500
        assert len(direct_page0.items) == 1000
        assert direct_page0.total_count == 505

        target_item = state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_NESTED_0503_B",
            course_number="",
            course_name="嵌套分页课程",
            teacher_name="教师B",
            course_type_code="TJKC",
        )

        mock_state.recorded_requests.clear()
        await monitor.run_one_cycle()

        rec_reqs = [
            req
            for req in mock_state.recorded_requests
            if req["path"].endswith("/elective/recommendedCourse.do")
        ]
        assert len(rec_reqs) == 2
        assert [
            json.loads(req["form"]["querySetting"])["pageNumber"] for req in rec_reqs
        ] == ["0", "1"]

        refreshed = state_db.get_watch_item(target_item.id)
        assert refreshed is not None
        assert refreshed.status == WatchStatus.CONFIRMED
        assert monitor.snapshot().state == MonitorState.IDLE
    finally:
        await monitor.shutdown()
        bus.close()
        await client.aclose()


async def test_inflight_cancel_does_not_clobber_auth_expired_with_rate_limit_or_server_error(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    """In-flight 403/502 returning after _on_session_expired must not clobber state or back off."""
    client, mock_state, bus, session_manager, rate_limiter, monitor, _clock = await _build_stack(
        app_config,
        state_db,
        session_store,
        heartbeat_idle_threshold_sec=0.0,
    )
    try:
        snap = await _login(session_manager)
        batch_code = snap.batch_code

        mock_state.courses["TC_TJKC_001"].selected_count = 60
        mock_state.courses["TC_TJKC_001"].is_full = True
        state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_TJKC_001",
            course_number="CS101",
            course_name="数据结构与算法",
            teacher_name="张伟",
            course_type_code="TJKC",
        )

        for injected_exc, setup_counter in (
            (RateLimitSignal(status_code=403, detail="WAF"), "rate_limit"),
            (UpstreamHttpError(status_code=502, detail="Bad Gateway"), "server_error"),
        ):
            if session_manager.snapshot().state != SessionState.ACTIVE:
                await _login(session_manager)
            rate_limiter.reset_breaker()

            entered = asyncio.Event()
            release = asyncio.Event()

            async def _gated_query(
                creds: AuthContext,
                *,
                student_code: str,
                campus: str,
                batch_code: str,
                course_type: CourseType,
                query_content: str,
                page_number: int = 0,
                page_size: int = 50,
                _entered: asyncio.Event = entered,
                _release: asyncio.Event = release,
                _exc: Exception = injected_exc,
            ) -> CourseSearchPage:
                _entered.set()
                await _release.wait()
                raise _exc

            client.query_courses = _gated_query  # type: ignore[method-assign]
            await monitor.start()
            await asyncio.wait_for(entered.wait(), timeout=2.0)

            # Prime counters right up to the circuit-breaker trip threshold so any unguarded
            # record_rate_limit()/record_server_error() call would flip state to PAUSED_RATE_LIMITED
            if setup_counter == "rate_limit":
                rate_limiter.record_rate_limit()
                rate_limiter.record_rate_limit()
                expected_rl = rate_limiter.consecutive_rate_limits
            else:
                for _ in range(4):
                    rate_limiter.record_server_error()
                expected_se = rate_limiter.consecutive_server_errors

            sub = bus.subscribe()

            # Concurrently expire session via heartbeat while query_courses is in flight
            mock_state.expire_current_session()
            await asyncio.wait_for(session_manager._heartbeat_tick(), timeout=2.0)
            assert monitor.snapshot().state == MonitorState.PAUSED_AUTH_EXPIRED

            # Now let the in-flight query fail with 403 or 502
            release.set()
            await asyncio.wait_for(monitor.shutdown(), timeout=2.0)
            events = await _drain_sub(sub)

            final_snap = monitor.snapshot()
            assert final_snap.state == MonitorState.PAUSED_AUTH_EXPIRED
            assert final_snap.backoff_until is None
            assert final_snap.cycles_completed == 0
            if setup_counter == "rate_limit":
                assert rate_limiter.consecutive_rate_limits == expected_rl
            else:
                assert rate_limiter.consecutive_server_errors == expected_se
            assert not any(
                ev.type == "monitor_updated"
                and (
                    ev.payload.get("state") == MonitorState.PAUSED_RATE_LIMITED.value
                    or ev.payload.get("backoff_until") is not None
                )
                for ev in events
            )
    finally:
        await monitor.shutdown()
        bus.close()
        await client.aclose()


async def test_start_revalidates_after_draining_prior_loop_task(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    """start() must re-validate preconditions AFTER draining any unwinding prior loop task."""
    client, mock_state, bus, session_manager, _rate_limiter, monitor, _clock = await _build_stack(
        app_config,
        state_db,
        session_store,
        heartbeat_idle_threshold_sec=0.0,
    )
    try:
        snap = await _login(session_manager)
        batch_code = snap.batch_code

        item = state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_TJKC_001",
            course_number="CS101",
            course_name="数据结构与算法",
            teacher_name="张伟",
            course_type_code="TJKC",
        )

        entered = asyncio.Event()
        release = asyncio.Event()

        async def _gated_query(
            creds: AuthContext,
            *,
            student_code: str,
            campus: str,
            batch_code: str,
            course_type: CourseType,
            query_content: str,
            page_number: int = 0,
            page_size: int = 50,
        ) -> CourseSearchPage:
            entered.set()
            await release.wait()
            return CourseSearchPage(
                items=[],
                total_count=0,
                page_number=page_number,
                page_size=page_size,
                raw_row_count=0,
            )

        client.query_courses = _gated_query  # type: ignore[method-assign]
        await monitor.start()
        await asyncio.wait_for(entered.wait(), timeout=2.0)

        # Heartbeat expires session -> monitor is PAUSED_AUTH_EXPIRED while old loop still awaits
        mock_state.expire_current_session()
        await asyncio.wait_for(session_manager._heartbeat_tick(), timeout=2.0)
        assert monitor.snapshot().state == MonitorState.PAUSED_AUTH_EXPIRED

        # User re-logs in, then calls start() while the old loop task is still draining
        await _login(session_manager)
        start_task = asyncio.create_task(monitor.start())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not start_task.done()

        # While start() is draining the prior loop, the sole watch item is removed!
        state_db.update_watch_status(item.id, WatchStatus.REMOVED)
        release.set()

        with pytest.raises(MonitorStartError):
            await asyncio.wait_for(start_task, timeout=2.0)
        assert monitor.snapshot().state != MonitorState.RUNNING

        # Also verify logout while draining prior loop raises MonitorStartError
        state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_TJKC_001",
            course_number="CS101",
            course_name="数据结构与算法",
            teacher_name="张伟",
            course_type_code="TJKC",
        )
        entered.clear()
        release.clear()
        await monitor.start()
        await asyncio.wait_for(entered.wait(), timeout=2.0)

        mock_state.expire_current_session()
        await asyncio.wait_for(session_manager._heartbeat_tick(), timeout=2.0)
        await _login(session_manager)

        start_task2 = asyncio.create_task(monitor.start())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await session_manager.logout()
        release.set()

        with pytest.raises(MonitorStartError):
            await asyncio.wait_for(start_task2, timeout=2.0)
        assert monitor.snapshot().state != MonitorState.RUNNING
    finally:
        await monitor.shutdown()
        bus.close()
        await client.aclose()


async def test_transient_full_phrases_negative_success_delayed_verify_and_is_full_flag(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    """Cover '已选满', negative '未成功', verify-attempt-2 confirmation, and isFull='1'."""
    client, mock_state, bus, session_manager, _rate_limiter, monitor, clock = await _build_stack(
        app_config,
        state_db,
        session_store,
        verify_max_attempts=3,
        verify_interval_sec=1.5,
    )
    try:
        snap = await _login(session_manager)
        batch_code = snap.batch_code

        # 1. "该教学班已选满" must stay WATCHING (NOT misclassified as BLOCKED via "已选")
        #    and must NOT call courseResult.do.
        mock_state.release_seat("TC_TJKC_001", seats=1)
        mock_state.set_next_select_error("TC_TJKC_001", "该教学班已选满")
        item_full_phrase = state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_TJKC_001",
            course_number="CS101",
            course_name="数据结构与算法",
            teacher_name="张伟",
            course_type_code="TJKC",
        )

        # 2. "选课未成功" must NOT match tentative success ("成功") or trigger 3 verify probes.
        mock_state.release_seat("TC_FANKC_001", seats=1)
        mock_state.set_next_select_error("TC_FANKC_001", "选课未成功，请稍后再试")
        item_neg_success = state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_FANKC_001",
            course_number="SE301",
            course_name="软件工程导论",
            teacher_name="赵敏",
            course_type_code="FANKC",
        )

        # 3. isFull="1" (TC_TJKC_FULL_FLAG has capacity=40, selected=38, isFull=True)
        #    must NEVER trigger submit_selection.
        item_full_flag = state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_TJKC_FULL_FLAG",
            course_number="CS205",
            course_name="操作系统原理",
            teacher_name="王强",
            course_type_code="TJKC",
        )

        mock_state.recorded_requests.clear()
        await monitor.run_one_cycle()

        rec_full_phrase = state_db.get_watch_item(item_full_phrase.id)
        rec_neg_success = state_db.get_watch_item(item_neg_success.id)
        rec_full_flag = state_db.get_watch_item(item_full_flag.id)
        assert rec_full_phrase is not None and rec_full_phrase.status == WatchStatus.WATCHING
        assert rec_neg_success is not None and rec_neg_success.status == WatchStatus.WATCHING
        assert rec_full_flag is not None and rec_full_flag.status == WatchStatus.WATCHING

        # Neither "该教学班已选满" nor "选课未成功" should have triggered courseResult.do!
        assert _count_path(mock_state, "/elective/courseResult.do") == 0
        # Only TC_TJKC_001 and TC_FANKC_001 hit volunteer.do; TC_TJKC_FULL_FLAG was skipped!
        volunteer_ids = [
            json.loads(req["form"]["addParam"])["data"]["teachingClassId"]
            for req in mock_state.recorded_requests
            if req["path"].endswith("/elective/volunteer.do")
        ]
        assert volunteer_ids == ["TC_TJKC_001", "TC_FANKC_001"]

        # 4. Delayed confirmation on verify attempt 2 (attempt 1 omits, attempt 2 includes)
        state_db.update_watch_status(item_full_phrase.id, WatchStatus.REMOVED)
        state_db.update_watch_status(item_neg_success.id, WatchStatus.REMOVED)
        state_db.update_watch_status(item_full_flag.id, WatchStatus.REMOVED)

        mock_state.release_seat("TC_XGXK_001", seats=1)
        item_delayed = state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_XGXK_001",
            course_number="GE101",
            course_name="云南民族文化赏析",
            teacher_name="周琳",
            course_type_code="XGXK",
        )

        orig_list_selected = client.list_selected_courses
        verify_calls = 0

        async def _delayed_list_selected(
            creds: AuthContext,
            *,
            student_code: str,
            batch_code: str,
        ) -> list[SelectedCourse]:
            nonlocal verify_calls
            verify_calls += 1
            results = await orig_list_selected(
                creds,
                student_code=student_code,
                batch_code=batch_code,
            )
            if verify_calls == 1:
                return [c for c in results if c.teaching_class_id != "TC_XGXK_001"]
            return results

        client.list_selected_courses = _delayed_list_selected  # type: ignore[method-assign]
        clock.sleeps.clear()

        await monitor.run_one_cycle()

        assert verify_calls == 2
        assert clock.sleeps.count(1.5) == 1
        rec_delayed = state_db.get_watch_item(item_delayed.id)
        assert rec_delayed is not None
        assert rec_delayed.status == WatchStatus.CONFIRMED
        assert rec_delayed.confirmed_at is not None
        assert monitor.snapshot().state == MonitorState.IDLE
    finally:
        await monitor.shutdown()
        bus.close()
        await client.aclose()


async def test_monitor_window_standby_auto_opens_on_server_clock_and_skip_wait(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    # 1. Verify YNU datetime parsing (Asia/Shanghai naive, ISO8601 UTC, invalid)
    cn_dt = parse_batch_datetime("2026-09-01 12:00:00")
    assert cn_dt is not None
    assert cn_dt.tzinfo == UTC
    assert (cn_dt.year, cn_dt.month, cn_dt.day, cn_dt.hour) == (2026, 9, 1, 4)
    assert parse_batch_datetime("2026-09-01T12:00:00Z") is not None
    assert parse_batch_datetime("not-a-timestamp") is None

    # 2. Future batch begin_time -> WAITING_WINDOW (zero course queries while waiting)
    #    -> advances virtual UTC clock -> emits window_opened -> grabs & confirms!
    virtual_utc = datetime(2026, 9, 1, 3, 59, 0, tzinfo=UTC)  # 11:59:00 CST (60s before 12:00)
    sleeps: list[float] = []

    async def advancing_sleeper(delay: float) -> None:
        nonlocal virtual_utc
        sleeps.append(delay)
        virtual_utc += timedelta(seconds=delay)
        await asyncio.sleep(0)

    clock = FakeClock()
    mock_app, mock_state = create_mock_ynu_app()
    client = YnuApiClient(
        base_url="https://xk.ynu.edu.cn",
        transport=httpx.ASGITransport(app=mock_app),
    )
    bus = EventBus()
    rate_limiter = RateLimiter(
        poll_interval_min_sec=5.0,
        poll_interval_max_sec=6.0,
        min_request_gap_sec=2.0,
        clock=clock,
        sleeper=clock.sleep,
    )
    session_manager = SessionManager(
        app_config,
        client,
        session_store,
        state_db,
        bus,
        clock=clock,
    )
    monitor = CourseMonitor(
        app_config,
        state_db,
        client,
        session_manager,
        rate_limiter,
        bus,
        sleeper=advancing_sleeper,
        clock=clock,
        utc_now=lambda: virtual_utc,
    )
    try:
        # Configure ROUND2 begin_time = 2026-09-01 12:00:00 CST (60s ahead of virtual_utc)
        round2 = next(b for b in mock_state.batches if b.code == "2026-2027-1-ROUND2")
        round2.begin_time = "2026-09-01 12:00:00"

        snap = await _login(session_manager)
        # Simulate +5000ms server clock offset AFTER login -> 55s remaining on server clock
        client._clock_offset_ms = 5000
        mock_state.release_seat("TC_TJKC_001", seats=1)
        item = state_db.upsert_watch_item(
            batch_code=snap.batch_code,
            teaching_class_id="TC_TJKC_001",
            course_number="CS101",
            course_name="数据结构与算法",
            teacher_name="张伟",
            course_type_code="TJKC",
        )
        sub = bus.subscribe()
        started = await monitor.start()
        assert started.state == MonitorState.WAITING_WINDOW
        assert started.window_opens_at == "2026-09-01T04:00:00+00:00"

        # Wait for the monitor loop to sleep through 55s (chunked 30s + 25s), open, and confirm
        for _ in range(100):
            rec = state_db.get_watch_item(item.id)
            if rec is not None and rec.status == WatchStatus.CONFIRMED:
                break
            await asyncio.sleep(0.01)

        rec_final = state_db.get_watch_item(item.id)
        assert rec_final is not None
        assert rec_final.status == WatchStatus.CONFIRMED
        assert sum(sleeps) == pytest.approx(55.0)
        events = await _drain_sub(sub)
        assert any(ev.type == "window_opened" for ev in events)
        assert any(ev.type == "course_confirmed" for ev in events)

        # 3. Explicit scheduled_start_at can be skipped immediately via ignore_window_wait=True
        mock_state.release_seat("TC_XGXK_001", seats=1)
        item2 = state_db.upsert_watch_item(
            batch_code=snap.batch_code,
            teaching_class_id="TC_XGXK_001",
            course_number="GE101",
            course_name="云南民族文化赏析",
            teacher_name="周琳",
            course_type_code="XGXK",
        )
        slow_gate = asyncio.Event()

        async def _blocking_sleeper(_delay: float) -> None:
            await slow_gate.wait()

        monitor._sleeper = _blocking_sleeper
        future_target = virtual_utc + timedelta(minutes=30)
        wait_snap = await monitor.start(
            scheduled_start_at=future_target,
            auto_wait_batch_open=False,
        )
        assert wait_snap.state == MonitorState.WAITING_WINDOW
        assert wait_snap.window_opens_at is not None

        skip_snap = await monitor.start(ignore_window_wait=True)
        assert skip_snap.state == MonitorState.RUNNING
        assert skip_snap.window_opens_at is None
        for _ in range(100):
            rec2 = state_db.get_watch_item(item2.id)
            if rec2 is not None and rec2.status == WatchStatus.CONFIRMED:
                break
            await asyncio.sleep(0.01)
        rec2_final = state_db.get_watch_item(item2.id)
        assert rec2_final is not None
        assert rec2_final.status == WatchStatus.CONFIRMED
    finally:
        await monitor.shutdown()
        bus.close()
        await client.aclose()


async def test_monitor_window_not_open_closed_and_crash_post_timeout_verify(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    client, mock_state, bus, session_manager, rate_limiter, monitor, clock = await _build_stack(
        app_config,
        state_db,
        session_store,
    )
    try:
        snap = await _login(session_manager)
        batch_code = snap.batch_code
        mock_state.release_seat("TC_TJKC_001", seats=1)
        item = state_db.upsert_watch_item(
            batch_code=batch_code,
            teaching_class_id="TC_TJKC_001",
            course_number="CS101",
            course_name="数据结构与算法",
            teacher_name="张伟",
            course_type_code="TJKC",
        )

        # 1. "未到选课时间" keeps WATCHING (never BLOCKED) and backs off 45s politely
        mock_state.set_next_select_error("TC_TJKC_001", "未到选课时间，暂不可选")
        clock.sleeps.clear()
        await monitor.run_one_cycle()
        rec_wait = state_db.get_watch_item(item.id)
        assert rec_wait is not None
        assert rec_wait.status == WatchStatus.WATCHING
        assert "低频守候" in rec_wait.last_message
        assert 45.0 in clock.sleeps

        # 2. "本轮选课已结束" preserves watch list and pauses monitor cleanly
        mock_state.set_next_select_error("TC_TJKC_001", "本轮选课已结束")
        await monitor.run_one_cycle()
        rec_closed = state_db.get_watch_item(item.id)
        assert rec_closed is not None
        assert rec_closed.status == WatchStatus.WATCHING
        assert monitor.snapshot().state == MonitorState.PAUSED_MANUAL
        assert "选课时间已结束" in monitor.snapshot().pause_reason

        # 3. Real crash sequence: 503 -> 502 HTML -> 200 Tomcat HTML -> auto-recover ->
        #    POST volunteer.do timeout after upstream accepted -> courseResult.do confirms!
        rate_limiter.reset_breaker()
        mock_state.set_server_error_responses(1, mode="503")
        await monitor.run_one_cycle()
        assert rate_limiter.consecutive_server_errors == 1

        mock_state.set_server_error_responses(1, mode="502_html")
        await monitor.run_one_cycle()
        assert rate_limiter.consecutive_server_errors == 2
        assert monitor.snapshot().state == MonitorState.WAITING_UPSTREAM

        mock_state.set_server_error_responses(1, mode="200_html")
        await monitor.run_one_cycle()
        assert rate_limiter.consecutive_server_errors == 3
        assert monitor.snapshot().state == MonitorState.WAITING_UPSTREAM
        assert session_manager.snapshot().state == SessionState.ACTIVE

        # Next attempt: query succeeds (auto-recovers!), then volunteer.do enrolls on server
        # but raises a transport timeout (status_code=None) -> verify via courseResult.do confirms!
        orig_submit = client.submit_selection

        async def _submit_then_timeout(
            creds: AuthContext,
            *,
            student_code: str,
            campus: str,
            batch_code: str,
            teaching_class_id: str,
            course_type: CourseType,
        ) -> tuple[str, str]:
            await orig_submit(
                creds,
                student_code=student_code,
                campus=campus,
                batch_code=batch_code,
                teaching_class_id=teaching_class_id,
                course_type=course_type,
            )
            raise UpstreamHttpError(status_code=None, detail="ReadTimeout after POST")

        client.submit_selection = _submit_then_timeout  # type: ignore[method-assign]
        await monitor.run_one_cycle()

        rec_confirmed = state_db.get_watch_item(item.id)
        assert rec_confirmed is not None
        assert rec_confirmed.status == WatchStatus.CONFIRMED
        assert rate_limiter.consecutive_server_errors == 0
        assert monitor.snapshot().state == MonitorState.IDLE
    finally:
        await monitor.shutdown()
        bus.close()
        await client.aclose()
