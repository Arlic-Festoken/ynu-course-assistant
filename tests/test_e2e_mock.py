from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx

from ynu_course_assistant.config import AppConfig
from ynu_course_assistant.engine.rate_limiter import RateLimiter
from ynu_course_assistant.mock_server import VALID_MOCK_CAPTCHA
from ynu_course_assistant.web import create_app


class _FastRateLimiter(RateLimiter):
    """Fast deterministic RateLimiter for E2E tests without real multi-second sleeps."""

    def __init__(self) -> None:
        self._now = 1_000.0
        super().__init__(
            poll_interval_min_sec=5.0,
            poll_interval_max_sec=6.0,
            min_request_gap_sec=2.0,
            clock=self._clock_now,
            sleeper=self._fast_sleep,
        )

    def _clock_now(self) -> float:
        return self._now

    async def _fast_sleep(self, seconds: float) -> None:
        self._now += seconds
        await asyncio.sleep(0.005)


@asynccontextmanager
async def _running_mock_app(
    tmp_data_dir: Path,
    *,
    lan: bool = False,
    lan_readonly: bool = False,
    lan_pin: str | None = None,
) -> AsyncIterator[Any]:
    config = AppConfig(
        data_dir=tmp_data_dir,
        mock=True,
        lan=lan,
        lan_readonly=lan_readonly,
    )
    limiter = _FastRateLimiter()
    app = create_app(
        config,
        lan_pin=lan_pin,
        rate_limiter=limiter,
        monitor_verify_interval_sec=0.0,
        sse_keepalive_sec=5.0,
    )
    # Speed up CourseMonitor's internal cycle/backoff sleeps for deterministic E2E execution.
    app.state.runtime.monitor._sleeper = limiter._fast_sleep
    app.state.runtime.monitor._clock = limiter._clock_now
    async with app.router.lifespan_context(app):
        yield app


def _make_client(
    app: Any,
    *,
    client_ip: str = "127.0.0.1",
    base_url: str = "http://127.0.0.1:8765",
) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, client=(client_ip, 54321))
    return httpx.AsyncClient(transport=transport, base_url=base_url)


async def _poll_until(
    predicate: Any,
    *,
    timeout_sec: float = 5.0,
    interval_sec: float = 0.01,
) -> Any:
    deadline = asyncio.get_running_loop().time() + timeout_sec
    last_value: Any = None
    while asyncio.get_running_loop().time() < deadline:
        last_value = await predicate()
        if last_value:
            return last_value
        await asyncio.sleep(interval_sec)
    raise AssertionError(f"Condition not met within {timeout_sec}s (last={last_value!r})")


async def _login(
    client: httpx.AsyncClient,
    *,
    student_code: str = "20231008888",
    password: str = "E2eSecret!2026",
) -> dict[str, Any]:
    captcha_resp = await client.post("/api/auth/captcha")
    assert captcha_resp.status_code == 200
    captcha = captcha_resp.json()
    assert captcha["challenge_id"]
    assert captcha["image_data_url"].startswith("data:image/png;base64,")

    login_resp = await client.post(
        "/api/auth/login",
        json={
            "challenge_id": captcha["challenge_id"],
            "student_code": student_code,
            "password": password,
            "verify_code": VALID_MOCK_CAPTCHA,
        },
    )
    assert login_resp.status_code == 200
    data: dict[str, Any] = login_resp.json()
    return data


async def test_e2e_preflight_login_search_grab_verify_and_401_resume(
    clean_ynu_env: None,
    tmp_data_dir: Path,
) -> None:
    async with _running_mock_app(tmp_data_dir) as app, _make_client(app) as client:
        # 1. Static SPA assets load cleanly with strict local/accessibility/XSS hygiene.
        index_resp = await client.get("/")
        assert index_resp.status_code == 200
        html = index_resp.text
        assert "preflight-view" in html
        assert "login-view" in html
        assert "workbench-view" in html
        assert "/static/app.css" in html
        assert "/static/app.js" in html
        assert '<meta name="color-scheme" content="light dark"' in html
        assert 'role="dialog"' not in html
        assert "aria-modal" not in html
        assert not re.search(
            r"""<(?:script|link)[^>]+(?:src|href)\s*=\s*["'](?:https?:)?//""",
            html,
            re.IGNORECASE,
        )

        css_resp = await client.get("/static/app.css")
        assert css_resp.status_code == 200
        assert "color-scheme: light dark" in css_resp.text
        assert "overscroll-behavior: contain" in css_resp.text
        assert "@container" in css_resp.text
        assert not re.search(r"@import\b", css_resp.text, re.IGNORECASE)
        assert not re.search(
            r"""url\(\s*["']?(?:https?:)?//""",
            css_resp.text,
            re.IGNORECASE,
        )

        js_resp = await client.get("/static/app.js")
        assert js_resp.status_code == 200
        assert ".innerHTML" not in js_resp.text
        assert "outerHTML" not in js_resp.text
        assert "insertAdjacentHTML" not in js_resp.text

        # 2. Preflight reports mock mode reachable and ready for login.
        preflight_resp = await client.get("/api/preflight")
        assert preflight_resp.status_code == 200
        preflight = preflight_resp.json()
        assert preflight["reachable"] is True
        assert preflight["ready_for_login"] is True
        assert preflight["mode"] == "mock"

        # 3. Manual CAPTCHA login -> ACTIVE session with confirmed active batch.
        session = await _login(client)
        assert session["state"] == "ACTIVE"
        assert session["student_code"] == "20231008888"
        assert session["batch_code"] == "2026-2027-1-ROUND2"
        assert (
            "2026-2027-1-ROUND2",
            "20231008888",
        ) in app.state.runtime.mock_state.confirmed_batches

        # 4. Course search returns mock public courses including conflict metadata.
        search_resp = await client.get(
            "/api/courses/search",
            params={"course_type": "public", "page": 0},
        )
        assert search_resp.status_code == 200
        search_data = search_resp.json()
        assert search_data["total_count"] >= 2
        by_id = {item["teaching_class_id"]: item for item in search_data["items"]}
        assert "TC_XGXK_001" in by_id
        assert "TC_XGXK_002" in by_id
        assert by_id["TC_XGXK_002"]["is_conflict"] is True
        assert by_id["TC_XGXK_002"]["conflict_desc"]

        # 5. Add 2 courses in the same conflict group ("grp-e2e").
        watch_a_resp = await client.post(
            "/api/watch",
            json={
                "teaching_class_id": "TC_XGXK_001",
                "course_number": "GE101",
                "course_name": "云南民族文化赏析",
                "teacher_name": "周琳",
                "course_type_code": "XGXK",
                "teaching_place": "呈贡校区 文汇楼1201 周三9-10节",
                "credit": "2.0",
                "conflict_group_id": "grp-e2e",
            },
        )
        assert watch_a_resp.status_code == 201
        watch_a = watch_a_resp.json()

        watch_b_resp = await client.post(
            "/api/watch",
            json={
                "teaching_class_id": "TC_TJKC_001",
                "course_number": "CS101",
                "course_name": "数据结构与算法",
                "teacher_name": "张伟",
                "course_type_code": "TJKC",
                "teaching_place": "呈贡校区 格物楼2101 周一3-4节",
                "credit": "4.0",
                "conflict_group_id": "grp-e2e",
            },
        )
        assert watch_b_resp.status_code == 201
        watch_b = watch_b_resp.json()

        # 6. Release 1 seat on course A -> start monitor -> verify CONFIRMED,
        #    sibling retired, and monitor IDLE.
        release_resp = await client.post(
            "/_mock/release-seat",
            json={"teaching_class_id": "TC_XGXK_001", "seats": 1},
        )
        assert release_resp.status_code == 200

        start_resp = await client.post("/api/monitor/start")
        assert start_resp.status_code == 200

        async def _is_grab_finished() -> dict[str, Any] | None:
            mon: dict[str, Any] = (await client.get("/api/monitor/status")).json()
            if mon["state"] == "IDLE":
                return mon
            return None

        mon_done = await _poll_until(_is_grab_finished)
        assert mon_done["state"] == "IDLE"
        assert mon_done["confirmed_count"] >= 1

        watch_list = (await client.get("/api/watch")).json()["items"]
        status_by_id = {item["id"]: item["status"] for item in watch_list}
        assert status_by_id[watch_a["id"]] == "CONFIRMED"
        assert status_by_id[watch_b["id"]] == "RETIRED_BY_CONFLICT"

        selected_resp = await client.get("/api/courses/selected")
        assert selected_resp.status_code == 200
        selected_ids = {
            item["teaching_class_id"] for item in selected_resp.json()["items"]
        }
        assert "TC_XGXK_001" in selected_ids

        # 7. Expire upstream session -> add course C -> start monitor -> PAUSED_AUTH_EXPIRED ->
        #    re-login via fresh CAPTCHA -> resume monitor -> RUNNING -> pause.
        expire_resp = await client.post("/_mock/expire-session")
        assert expire_resp.status_code == 200

        watch_c_resp = await client.post(
            "/api/watch",
            json={
                "teaching_class_id": "TC_TYKC_001",
                "course_number": "PE105",
                "course_name": "羽毛球（提高班）",
                "teacher_name": "郑健",
                "course_type_code": "TYKC",
                "teaching_place": "呈贡校区 体育馆B场 周四7-8节",
                "credit": "1.0",
            },
        )
        assert watch_c_resp.status_code == 201

        start_after_expire = await client.post("/api/monitor/start")
        assert start_after_expire.status_code == 200

        async def _is_paused_auth_expired() -> dict[str, Any] | None:
            mon: dict[str, Any] = (await client.get("/api/monitor/status")).json()
            if mon["state"] == "PAUSED_AUTH_EXPIRED":
                return mon
            return None

        mon_expired = await _poll_until(_is_paused_auth_expired)
        assert mon_expired["state"] == "PAUSED_AUTH_EXPIRED"

        auth_after_expire = (await client.get("/api/auth/status")).json()
        assert auth_after_expire["state"] == "EXPIRED"

        relogin_snap = await _login(client)
        assert relogin_snap["state"] == "ACTIVE"
        assert relogin_snap["generation"] > session["generation"]

        resume_resp = await client.post("/api/monitor/resume")
        assert resume_resp.status_code == 200
        assert resume_resp.json()["state"] == "RUNNING"

        pause_resp = await client.post("/api/monitor/pause", json={"reason": "E2E 完成暂停"})
        assert pause_resp.status_code == 200
        assert pause_resp.json()["state"] == "PAUSED_MANUAL"

        # Strictly add-only invariant: never call any drop/delete endpoint upstream.
        recorded_paths = [req["path"] for req in app.state.runtime.mock_state.recorded_requests]
        assert not any("deleteVolunteer" in p for p in recorded_paths)


async def test_e2e_ghost_seat_and_403_circuit_breaker(
    clean_ynu_env: None,
    tmp_data_dir: Path,
) -> None:
    async with _running_mock_app(tmp_data_dir) as app, _make_client(app) as client:
        await _login(client)

        watch_resp = await client.post(
            "/api/watch",
            json={
                "teaching_class_id": "TC_XGXK_001",
                "course_number": "GE101",
                "course_name": "云南民族文化赏析",
                "teacher_name": "周琳",
                "course_type_code": "XGXK",
                "credit": "2.0",
            },
        )
        assert watch_resp.status_code == 201
        watch_id = watch_resp.json()["id"]

        # Enable ghost-seat mode via /_mock/ghost-seat.
        ghost_resp = await client.post(
            "/_mock/ghost-seat",
            json={"teaching_class_id": "TC_XGXK_001", "enabled": True},
        )
        assert ghost_resp.status_code == 200

        start_resp = await client.post("/api/monitor/start")
        assert start_resp.status_code == 200

        async def _completed_one_cycle() -> dict[str, Any] | None:
            mon: dict[str, Any] = (await client.get("/api/monitor/status")).json()
            if mon["cycles_completed"] >= 1:
                return mon
            return None

        await _poll_until(_completed_one_cycle)
        await client.post("/api/monitor/pause", json={"reason": "核验幽灵余量结果"})

        watch_items = (await client.get("/api/watch")).json()["items"]
        target = next(item for item in watch_items if item["id"] == watch_id)
        assert target["status"] == "WATCHING"
        assert target["confirmed_at"] is None
        assert "未出现在已选列表" in target["last_message"]

        selected_ids = {
            item["teaching_class_id"]
            for item in (await client.get("/api/courses/selected")).json()["items"]
        }
        assert "TC_XGXK_001" not in selected_ids

        # Trigger 3 consecutive WAF HTTP 403 responses via /_mock/rate-limit -> circuit breaker.
        rl_resp = await client.post("/_mock/rate-limit", json={"count": 3})
        assert rl_resp.status_code == 200

        resume_resp = await client.post("/api/monitor/resume")
        assert resume_resp.status_code == 200

        async def _is_paused_rate_limited() -> dict[str, Any] | None:
            mon: dict[str, Any] = (await client.get("/api/monitor/status")).json()
            if mon["state"] == "PAUSED_RATE_LIMITED":
                return mon
            return None

        mon_rl = await _poll_until(_is_paused_rate_limited)
        assert mon_rl["state"] == "PAUSED_RATE_LIMITED"
        assert mon_rl["pause_reason"]

        logs = (await client.get("/api/logs", params={"level": "WARN"})).json()["items"]
        assert any(entry["event_type"] == "rate_limited" for entry in logs)


async def test_e2e_lan_readonly_serves_spa_and_enforces_pin_gate(
    clean_ynu_env: None,
    tmp_data_dir: Path,
) -> None:
    async with _running_mock_app(
        tmp_data_dir,
        lan=True,
        lan_readonly=True,
        lan_pin="654321",
    ) as app, _make_client(
        app,
        client_ip="192.168.1.42",
        base_url="http://192.168.1.10:8765",
    ) as remote:
        # Static UI assets and LAN auth status must load before PIN so SPA can prompt for PIN.
        assert (await remote.get("/")).status_code == 200
        assert (await remote.get("/static/app.css")).status_code == 200
        assert (await remote.get("/static/app.js")).status_code == 200

        status_before = (await remote.get("/api/lan-auth/status")).json()
        assert status_before == {
            "lan_enabled": True,
            "lan_readonly": True,
            "is_loopback": False,
            "authenticated": False,
        }
        assert (await remote.get("/api/preflight")).status_code == 401

        unlock_resp = await remote.post("/api/lan-auth", json={"pin": "654321"})
        assert unlock_resp.status_code == 200
        assert unlock_resp.json()["authenticated"] is True

        assert (await remote.get("/api/preflight")).status_code == 200
        assert (await remote.post("/api/auth/captcha")).status_code == 403


async def test_e2e_batch_switch_marks_stale_and_timetable_loads(
    clean_ynu_env: None,
    tmp_data_dir: Path,
) -> None:
    async with _running_mock_app(tmp_data_dir) as app, _make_client(app) as client:
        session = await _login(client)
        assert session["batch_code"] == "2026-2027-1-ROUND2"

        # Verify read-only weekly timetable returns arranged and unarranged courses.
        tt_resp = await client.get("/api/courses/timetable")
        assert tt_resp.status_code == 200
        tt_data = tt_resp.json()
        assert len(tt_data["arranged"]) >= 1
        assert any(
            entry["course_name"] == "高等数学（上）" and entry["day_of_week"] == 1
            for entry in tt_data["arranged"]
        )
        assert len(tt_data["unarranged"]) >= 1
        assert any(
            entry.get("courseName") == "大学生创新创业实践"
            for entry in tt_data["unarranged"]
        )

        # Add a watch item under ROUND2.
        watch_resp = await client.post(
            "/api/watch",
            json={
                "teaching_class_id": "TC_XGXK_001",
                "course_number": "GE101",
                "course_name": "云南民族文化赏析",
                "teacher_name": "周琳",
                "course_type_code": "XGXK",
                "credit": "2.0",
            },
        )
        assert watch_resp.status_code == 201
        watch_id = watch_resp.json()["id"]
        assert watch_resp.json()["status"] == "WATCHING"

        # Switch mock upstream to a new open batch, refresh batches, and select it.
        switch_resp = await client.post(
            "/_mock/switch-batch",
            json={
                "batch_code": "2026-2027-1-ROUND3",
                "batch_name": "2026秋季第三轮补选",
            },
        )
        assert switch_resp.status_code == 200

        refresh_resp = await client.get("/api/batches", params={"refresh": "true"})
        assert refresh_resp.status_code == 200
        refreshed_batches = refresh_resp.json()["available_batches"]
        round3 = next(
            (b for b in refreshed_batches if b["code"] == "2026-2027-1-ROUND3"),
            None,
        )
        assert round3 is not None
        assert round3["is_open"] is True

        select_resp = await client.post(
            "/api/batches/select",
            json={"batch_code": "2026-2027-1-ROUND3"},
        )
        assert select_resp.status_code == 200
        selected_snap = select_resp.json()
        assert selected_snap["batch_code"] == "2026-2027-1-ROUND3"
        assert selected_snap["stale_batch_count"] == 1

        watch_items = (await client.get("/api/watch")).json()["items"]
        updated_item = next(item for item in watch_items if item["id"] == watch_id)
        assert updated_item["status"] == "STALE_BATCH"


async def test_e2e_static_ui_csp_hygiene_and_watch_ergonomics(
    clean_ynu_env: None,
    tmp_data_dir: Path,
) -> None:
    async with _running_mock_app(tmp_data_dir) as app, _make_client(app) as client:
        # 1. Verify SPA + static assets satisfy strict CSP hygiene and carry new UX affordances
        index_resp = await client.get("/")
        assert index_resp.status_code == 200
        assert "default-src 'self'" in index_resp.headers.get("content-security-policy", "")
        html = index_resp.text
        assert '<script src="/static/theme-init.js"></script>' in html
        assert 'id="monitor-safety-pill"' in html
        assert 'id="monitor-countdown-badge"' in html
        assert 'id="search-force-refresh-btn"' in html
        assert 'id="filter-only-available"' in html
        assert 'id="watch-cleanup-btn"' in html
        assert 'id="theme-radio-system"' in html
        assert 'id="settings-notify-btn"' in html
        assert "style=" not in html
        # Zero inline <script> blocks (every <script> tag must have a src= attribute)
        for script_tag in re.findall(r"<script\b[^>]*>", html, flags=re.IGNORECASE):
            assert "src=" in script_tag.lower()

        theme_js = (await client.get("/static/theme-init.js")).text
        app_js = (await client.get("/static/app.js")).text
        app_css = (await client.get("/static/app.css")).text
        assert "color-scheme" in theme_js
        for forbidden in (".style.", "innerHTML", "outerHTML", "insertAdjacentHTML", "eval("):
            assert forbidden not in app_js
            assert forbidden not in theme_js
        assert "content-visibility: auto" in app_css
        assert ".seat-meter" in app_css

        # 2. Verify live ergonomic workflow: login -> add 2 watch items -> edit group -> reorder
        await _login(client)
        w1 = (
            await client.post(
                "/api/watch",
                json={
                    "teaching_class_id": "TC_TJKC_001",
                    "course_name": "机器学习导论",
                    "course_type_code": "TJKC",
                },
            )
        ).json()
        w2 = (
            await client.post(
                "/api/watch",
                json={
                    "teaching_class_id": "TC_XGXK_001",
                    "course_name": "云南民族文化赏析",
                    "course_type_code": "XGXK",
                },
            )
        ).json()

        patched = await client.patch(
            f"/api/watch/{w1['id']}",
            json={"conflict_group_id": "主修优先组"},
        )
        assert patched.status_code == 200
        assert patched.json()["conflict_group_id"] == "主修优先组"

        reordered = await client.post(
            "/api/watch/reorder",
            json={"item_ids": [w2["id"], w1["id"]]},
        )
        assert reordered.status_code == 200
        assert [it["id"] for it in reordered.json()["items"]] == [w2["id"], w1["id"]]

        health = (await client.get("/api/health")).json()
        assert health["ok"] is True
        assert health["active_watch_count"] == 2
        assert health["safety"]["safety_level"] == "safe"


async def test_e2e_portal_closed_maintenance_recovery_crash_self_heal_and_window_countdown(
    clean_ynu_env: None,
    tmp_data_dir: Path,
) -> None:
    async with _running_mock_app(tmp_data_dir) as app, _make_client(app) as client:
        # 1. Verify new resilience UI controls & strict CSP hygiene
        html = (await client.get("/")).text
        for required_id in (
            'id="preflight-autowatch-bar"',
            'id="pf-autowatch-btn"',
            'id="monitor-schedule-btn"',
            'id="monitor-skip-wait-btn"',
            'id="schedule-dialog"',
            'id="mock-crash-btn"',
            'id="mock-window-btn"',
            'id="login-retry-restore-btn"',
            'id="mode-switch-bar"',
            'id="mode-real-btn"',
            'id="mode-mock-btn"',
            'id="pf-keep-awake-toggle-btn"',
            'id="pf-device-access-btn"',
            'id="pf-shutdown-btn"',
            'id="wb-keep-awake-btn"',
            'id="wb-mode-switch-btn"',
            'id="wb-shutdown-btn"',
            'id="device-access-dialog"',
            'id="shutdown-dialog"',
            'id="server-shutdown-banner"',
        ):
            assert required_id in html
        assert "style=" not in html
        for script_tag in re.findall(r"<script\b[^>]*>", html, flags=re.IGNORECASE):
            assert "src=" in script_tag.lower()

        # 2. Scenario A: Portal closed / maintenance (503) -> preflight not ready -> reopens -> OK
        closed = await client.post(
            "/_mock/portal-status",
            json={"open": False, "status_code": 503},
        )
        assert closed.status_code == 200
        pf_closed = (await client.get("/api/preflight")).json()
        assert pf_closed["ready_for_login"] is False
        assert pf_closed["http_status"] == 503

        reopened = await client.post("/_mock/portal-status", json={"open": True})
        assert reopened.status_code == 200
        pf_open = (await client.get("/api/preflight")).json()
        assert pf_open["ready_for_login"] is True
        assert pf_open["http_status"] == 200

        # 3. Scenario B: Batch window not yet open -> WAITING_WINDOW -> auto-opens -> grabs!
        await _login(client)
        w1 = (
            await client.post(
                "/api/watch",
                json={
                    "teaching_class_id": "TC_TJKC_001",
                    "course_number": "CS101",
                    "course_name": "数据结构与算法",
                    "teacher_name": "张伟",
                    "course_type_code": "TJKC",
                },
            )
        ).json()
        await client.post(
            "/_mock/release-seat",
            json={"teaching_class_id": "TC_TJKC_001", "seats": 1},
        )

        # Open batch 3.0s in the future so WAITING_WINDOW is observed and opens promptly
        win_resp = await client.post("/_mock/batch-window", json={"opens_in_sec": 3.0})
        assert win_resp.status_code == 200
        await client.get("/api/batches", params={"refresh": "true"})

        start_resp = await client.post("/api/monitor/start")
        assert start_resp.status_code == 200
        assert start_resp.json()["state"] == "WAITING_WINDOW"
        assert start_resp.json()["window_opens_at"] is not None

        async def _w1_confirmed() -> bool:
            items = (await client.get("/api/watch")).json()["items"]
            target = next((it for it in items if it["id"] == w1["id"]), None)
            return target is not None and target["status"] == "CONFIRMED"

        await _poll_until(_w1_confirmed, timeout_sec=8.0, interval_sec=0.1)

        # 4. Scenario C: 3x 502 HTML crash burst -> WAITING_UPSTREAM self-heal -> grabs w2!
        w2 = (
            await client.post(
                "/api/watch",
                json={
                    "teaching_class_id": "TC_XGXK_001",
                    "course_number": "GE101",
                    "course_name": "云南民族文化赏析",
                    "teacher_name": "周琳",
                    "course_type_code": "XGXK",
                },
            )
        ).json()
        await client.post(
            "/_mock/release-seat",
            json={"teaching_class_id": "TC_XGXK_001", "seats": 1},
        )
        await client.post(
            "/_mock/server-error",
            json={"count": 3, "mode": "502_html"},
        )

        # Use fast sleeper on monitor so 15s+30s crash recovery completes quickly in E2E
        async def _fast_monitor_sleep(_delay: float) -> None:
            await asyncio.sleep(0.01)

        app.state.runtime.monitor._sleeper = _fast_monitor_sleep
        start2 = await client.post("/api/monitor/start", json={"ignore_window_wait": True})
        assert start2.status_code == 200

        async def _w2_confirmed() -> bool:
            items = (await client.get("/api/watch")).json()["items"]
            target = next((it for it in items if it["id"] == w2["id"]), None)
            return target is not None and target["status"] == "CONFIRMED"

        await _poll_until(_w2_confirmed, timeout_sec=6.0, interval_sec=0.05)
        assert (await client.get("/api/auth/status")).json()["state"] == "ACTIVE"
        logs = (await client.get("/api/logs", params={"limit": "50"})).json()["items"]
        assert any(row["event_type"] == "upstream_outage_recovering" for row in logs)
        assert any(row["event_type"] == "upstream_recovered" for row in logs)
        assert any(row["event_type"] == "window_opened" for row in logs)
