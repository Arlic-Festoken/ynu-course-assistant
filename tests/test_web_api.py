from __future__ import annotations

import asyncio
import contextlib
import json
import signal
import socket
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from ynu_course_assistant.cli import (
    GracefulUvicornServer,
    build_parser,
    config_from_args,
    detect_lan_ipv4,
    format_startup_banner,
)
from ynu_course_assistant.cli import main as cli_main
from ynu_course_assistant.config import AppConfig
from ynu_course_assistant.engine import MonitorState
from ynu_course_assistant.engine.rate_limiter import Priority, RateLimiter
from ynu_course_assistant.keep_awake import KeepAwakeManager
from ynu_course_assistant.mock_server import VALID_MOCK_CAPTCHA
from ynu_course_assistant.storage.db import StateDB, WatchStatus
from ynu_course_assistant.storage.session_store import StoredSession
from ynu_course_assistant.web import (
    MAX_ACTIVE_WATCH_ITEMS,
    SECURITY_RESPONSE_HEADERS,
    LanAuthGuard,
    SecurityMiddleware,
    create_app,
)
from ynu_course_assistant.web.app import resolve_static_dir


class _RecordingRateLimiter(RateLimiter):
    """Deterministic RateLimiter subclass that records acquire calls without wall-clock sleeps."""

    def __init__(self) -> None:
        self._now = 100.0
        self.acquire_log: list[tuple[Priority, float]] = []
        self.sleep_log: list[float] = []
        super().__init__(
            poll_interval_min_sec=10.0,
            poll_interval_max_sec=18.0,
            min_request_gap_sec=2.0,
            clock=self._clock_now,
            sleeper=self._fake_sleep,
        )

    def _clock_now(self) -> float:
        return self._now

    async def _fake_sleep(self, seconds: float) -> None:
        self.sleep_log.append(seconds)
        self._now += seconds
        await asyncio.sleep(0)

    async def acquire(
        self,
        priority: Priority = "monitor",
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        await super().acquire(priority=priority, cancel_event=cancel_event)
        self.acquire_log.append((priority, self._now))


@asynccontextmanager
async def _running_app(
    config: AppConfig,
    *,
    lan_pin: str | None = None,
    rate_limiter: RateLimiter | None = None,
    security_clock: Any | None = None,
    sse_keepalive_sec: float = 15.0,
) -> AsyncIterator[Any]:
    kwargs: dict[str, Any] = {
        "lan_pin": lan_pin,
        "rate_limiter": rate_limiter,
        "monitor_verify_interval_sec": 0.0,
        "sse_keepalive_sec": sse_keepalive_sec,
    }
    if security_clock is not None:
        kwargs["security_clock"] = security_clock
    app = create_app(config, **kwargs)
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


async def _login_via_api(
    client: httpx.AsyncClient,
    *,
    student_code: str = "20231001001",
    password: str = "SecretPass!2026",
) -> dict[str, Any]:
    captcha_resp = await client.post("/api/auth/captcha")
    assert captcha_resp.status_code == 200
    captcha_data = captcha_resp.json()
    assert captcha_data["challenge_id"]
    assert captcha_data["image_data_url"].startswith("data:image/")

    login_resp = await client.post(
        "/api/auth/login",
        json={
            "challenge_id": captcha_data["challenge_id"],
            "student_code": student_code,
            "password": password,
            "verify_code": VALID_MOCK_CAPTCHA,
        },
    )
    assert login_resp.status_code == 200
    data: dict[str, Any] = login_resp.json()
    return data


async def _send_raw_asgi_http(
    app: Any,
    *,
    path: str = "/api/auth/status",
    method: str = "GET",
    headers: list[tuple[bytes, bytes]],
    client: tuple[str, int] = ("127.0.0.1", 54321),
) -> tuple[int, bytes]:
    """Invoke ASGI app directly to test malformed/missing/duplicate Host headers."""
    status_code = 0
    body_chunks: list[bytes] = []
    sent_request = False

    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": headers,
        "client": client,
        "server": ("127.0.0.1", 8765),
    }

    async def _receive() -> dict[str, Any]:
        nonlocal sent_request
        if not sent_request:
            sent_request = True
            return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "http.disconnect"}

    async def _send(message: dict[str, Any]) -> None:
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
        elif message["type"] == "http.response.body":
            body_chunks.append(bytes(message.get("body", b"")))

    await app(scope, _receive, _send)
    return status_code, b"".join(body_chunks)


async def test_local_mode_blocks_non_loopback_host_header(
    clean_ynu_env: None,
    tmp_data_dir: Path,
) -> None:
    config = AppConfig(data_dir=tmp_data_dir, mock=True, lan=False, lan_readonly=False)
    async with (
        _running_app(config, rate_limiter=_RecordingRateLimiter()) as app,
        _make_client(app) as client,
    ):
        ok_ip = await client.get("/api/auth/status", headers={"Host": "127.0.0.1:8765"})
        assert ok_ip.status_code == 200

        ok_localhost = await client.get(
            "/api/auth/status",
            headers={"Host": "localhost:8765"},
        )
        assert ok_localhost.status_code == 200

        ok_ipv6 = await client.get("/api/auth/status", headers={"Host": "[::1]:8765"})
        assert ok_ipv6.status_code == 200

        ok_root = await client.get("/", headers={"Host": "localhost:8765"})
        assert ok_root.status_code == 200

        blocked = await client.get(
            "/api/auth/status",
            headers={"Host": "evil.example.com"},
        )
        assert blocked.status_code == 403

        blocked_port = await client.get(
            "/api/auth/status",
            headers={"Host": "evil.example.com:8765"},
        )
        assert blocked_port.status_code == 403

        blocked_root = await client.get("/", headers={"Host": "localhost.evil.com:8765"})
        assert blocked_root.status_code == 403


async def test_lan_mode_pin_auth_and_5_failure_lockout(
    clean_ynu_env: None,
    tmp_data_dir: Path,
) -> None:
    now = [1000.0]

    def fake_clock() -> float:
        return now[0]

    config = AppConfig(data_dir=tmp_data_dir, mock=True, lan=True, lan_readonly=False)
    async with _running_app(
        config,
        lan_pin="654321",
        rate_limiter=_RecordingRateLimiter(),
        security_clock=fake_clock,
    ) as app:
        assert app.state.runtime.security.pin == "654321"

        # Loopback client passes without LAN cookie.
        async with _make_client(app, client_ip="127.0.0.1") as local_client:
            local_resp = await local_client.get("/api/auth/status")
            assert local_resp.status_code == 200

        # Non-loopback client IP 192.168.1.50
        async with _make_client(
            app,
            client_ip="192.168.1.50",
            base_url="http://192.168.1.10:8765",
        ) as remote_a:
            # Static index & lan-auth status are accessible before PIN auth,
            # and status NEVER leaks the PIN.
            root_resp = await remote_a.get("/")
            assert root_resp.status_code == 200
            assert "654321" not in root_resp.text

            status_resp = await remote_a.get("/api/lan-auth/status")
            assert status_resp.status_code == 200
            status_body = status_resp.json()
            assert status_body == {
                "lan_enabled": True,
                "lan_readonly": False,
                "is_loopback": False,
                "authenticated": False,
            }
            assert "654321" not in status_resp.text

            # Spoofing X-Forwarded-For: 127.0.0.1 MUST NOT bypass LAN PIN auth!
            spoofed = await remote_a.get(
                "/api/auth/status",
                headers={"X-Forwarded-For": "127.0.0.1"},
            )
            assert spoofed.status_code == 401

            # Unauthenticated /api/* and /_mock/* are rejected with 401.
            unauth = await remote_a.get("/api/auth/status")
            assert unauth.status_code == 401
            unauth_mock = await remote_a.get("/_mock/state")
            assert unauth_mock.status_code == 401

            # 5 consecutive wrong PIN attempts trigger 300s lockout.
            statuses: list[int] = []
            for _ in range(5):
                bad = await remote_a.post("/api/lan-auth", json={"pin": "000000"})
                statuses.append(bad.status_code)
            assert statuses[:4] == [401, 401, 401, 401]
            assert statuses[4] in {401, 429}

            # 6th attempt MUST return 429 with Retry-After EVEN WITH CORRECT PIN!
            locked = await remote_a.post("/api/lan-auth", json={"pin": "654321"})
            assert locked.status_code == 429
            retry_after = int(locked.headers["Retry-After"])
            assert 1 <= retry_after <= 300
            assert "654321" not in locked.text

            # Still rejected before 300s elapses.
            now[0] += 299.0
            still_locked = await remote_a.post("/api/lan-auth", json={"pin": "654321"})
            assert still_locked.status_code == 429

        # Fresh IP 192.168.1.51 is NOT locked out and authenticates cleanly.
        async with _make_client(
            app,
            client_ip="192.168.1.51",
            base_url="http://192.168.1.10:8765",
        ) as remote_b:
            ok_auth = await remote_b.post("/api/lan-auth", json={"pin": "654321"})
            assert ok_auth.status_code == 200
            assert "654321" not in ok_auth.text
            set_cookie = ok_auth.headers.get("set-cookie", "")
            assert "ynu_lan_session=" in set_cookie
            assert "httponly" in set_cookie.lower()
            assert "samesite=strict" in set_cookie.lower()

            authed_status = await remote_b.get("/api/lan-auth/status")
            assert authed_status.status_code == 200
            assert authed_status.json()["authenticated"] is True
            assert "654321" not in authed_status.text

            api_ok = await remote_b.get("/api/auth/status")
            assert api_ok.status_code == 200

        # Once 300s lockout finishes, 192.168.1.50 can authenticate again.
        now[0] += 2.0
        async with _make_client(
            app,
            client_ip="192.168.1.50",
            base_url="http://192.168.1.10:8765",
        ) as remote_a_after:
            unlocked = await remote_a_after.post("/api/lan-auth", json={"pin": "654321"})
            assert unlocked.status_code == 200


async def test_lan_readonly_blocks_remote_login_but_allows_status_view(
    clean_ynu_env: None,
    tmp_data_dir: Path,
) -> None:
    config = AppConfig(data_dir=tmp_data_dir, mock=True, lan_readonly=True)
    assert config.lan is True
    assert config.lan_readonly is True

    async with _running_app(
        config,
        lan_pin="246810",
        rate_limiter=_RecordingRateLimiter(),
    ) as app:
        # Loopback client CAN still log in and create watch items in --lan-readonly mode.
        async with _make_client(app, client_ip="127.0.0.1") as local_client:
            snap = await _login_via_api(local_client)
            assert snap["state"] == "ACTIVE"

        async with _make_client(
            app,
            client_ip="192.168.1.88",
            base_url="http://192.168.1.10:8765",
        ) as remote:
            # Must authenticate with PIN first.
            assert (await remote.get("/api/watch")).status_code == 401
            assert (await remote.post("/api/auth/login", json={})).status_code == 401

            auth_resp = await remote.post("/api/lan-auth", json={"pin": "246810"})
            assert auth_resp.status_code == 200

            # GET read endpoints succeed once PIN-authenticated.
            for path in (
                "/api/preflight",
                "/api/auth/status",
                "/api/batches",
                "/api/watch",
                "/api/monitor/status",
                "/api/logs",
                "/api/settings",
                "/api/courses/selected",
            ):
                resp = await remote.get(path)
                assert resp.status_code == 200, (
                    f"Expected 200 on GET {path}, got {resp.status_code}"
                )

            # Remote write & login endpoints AND /_mock/* are rejected with 403!
            forbidden_calls = [
                remote.post("/api/auth/captcha"),
                remote.post(
                    "/api/auth/login",
                    json={
                        "challenge_id": "fake",
                        "student_code": "20231001001",
                        "password": "SecretPass!2026",
                        "verify_code": VALID_MOCK_CAPTCHA,
                    },
                ),
                remote.post("/api/auth/logout"),
                remote.post("/api/batches/select", json={"batch_code": "2026-2027-1-ROUND2"}),
                remote.post(
                    "/api/watch",
                    json={
                        "teaching_class_id": "TC_XGXK_001",
                        "course_name": "云南民族文化赏析",
                        "course_type_code": "XGXK",
                    },
                ),
                remote.delete("/api/watch/1"),
                remote.post("/api/watch/1/retry"),
                remote.post("/api/monitor/start"),
                remote.post("/api/monitor/pause"),
                remote.post("/api/monitor/resume"),
                remote.patch(
                    "/api/settings",
                    json={"poll_interval_min_sec": 8.0, "poll_interval_max_sec": 15.0},
                ),
                remote.get("/_mock/state"),
                remote.post("/_mock/expire-session"),
            ]
            for coro in forbidden_calls:
                resp = await coro
                assert resp.status_code == 403
                assert "只读模式" in resp.json()["detail"]


async def test_full_api_workflow_never_leaks_tokens_or_passwords(
    clean_ynu_env: None,
    tmp_data_dir: Path,
) -> None:
    secret_password = "SecretPass!2026"
    limiter = _RecordingRateLimiter()
    config = AppConfig(data_dir=tmp_data_dir, mock=True, lan=False)

    all_response_texts: list[str] = []

    async with _running_app(config, rate_limiter=limiter) as app, _make_client(app) as client:
        # 1. Preflight (verify interactive rate-limiter pacing)
        preflight_before = len(limiter.acquire_log)
        preflight_resp = await client.get("/api/preflight")
        assert preflight_resp.status_code == 200
        all_response_texts.append(preflight_resp.text)
        assert preflight_resp.json()["ready_for_login"] is True
        assert preflight_resp.json()["mode"] == "mock"
        preflight_acquires = limiter.acquire_log[preflight_before:]
        assert len(preflight_acquires) == 1
        assert preflight_acquires[0][0] == "interactive"

        # 2. Malformed login 422 (dict and bare non-dict JSON) must NOT echo password.
        malformed_login = await client.post(
            "/api/auth/login",
            json={"student_code": "20231001001", "password": secret_password},
        )
        assert malformed_login.status_code == 422
        all_response_texts.append(malformed_login.text)
        assert secret_password not in malformed_login.text

        raw_string_login = await client.post(
            "/api/auth/login",
            content=b'"MySuperSecretPwd999"',
            headers={"Content-Type": "application/json"},
        )
        assert raw_string_login.status_code == 422
        all_response_texts.append(raw_string_login.text)
        assert "MySuperSecretPwd999" not in raw_string_login.text

        # 2b. Wrong CAPTCHA login returns 400 and never leaks password.
        bad_captcha_resp = await client.post("/api/auth/captcha")
        assert bad_captcha_resp.status_code == 200
        bad_login_resp = await client.post(
            "/api/auth/login",
            json={
                "challenge_id": bad_captcha_resp.json()["challenge_id"],
                "student_code": "20231001001",
                "password": secret_password,
                "verify_code": "WRONG",
            },
        )
        assert bad_login_resp.status_code == 400
        all_response_texts.append(bad_login_resp.text)
        assert secret_password not in bad_login_resp.text

        # 3. Captcha + Login
        captcha_resp = await client.post("/api/auth/captcha")
        assert captcha_resp.status_code == 200
        all_response_texts.append(captcha_resp.text)
        challenge_id = captcha_resp.json()["challenge_id"]

        login_resp = await client.post(
            "/api/auth/login",
            json={
                "challenge_id": challenge_id,
                "student_code": "20231001001",
                "password": secret_password,
                "verify_code": VALID_MOCK_CAPTCHA,
            },
        )
        assert login_resp.status_code == 200
        all_response_texts.append(login_resp.text)
        login_data = login_resp.json()
        assert login_data["state"] == "ACTIVE"
        assert login_data["batch_code"] == "2026-2027-1-ROUND2"

        # Capture actual upstream secrets from mock state to prove ZERO leakage.
        mock_state = app.state.runtime.mock_state
        assert mock_state is not None
        assert len(mock_state.active_sessions) == 1
        active_session = next(iter(mock_state.active_sessions.values()))
        secret_values = [
            secret_password,
            active_session.token,
            active_session.cookie_weu,
            active_session.cookie_jsessionid,
        ]
        assert all(secret_values)

        # 4. Courses search
        search_resp = await client.get(
            "/api/courses/search",
            params={"course_type": "public", "keyword": "云南", "page": 0, "page_size": 50},
        )
        assert search_resp.status_code == 200
        all_response_texts.append(search_resp.text)
        search_data = search_resp.json()
        assert len(search_data["items"]) >= 1
        assert search_data["items"][0]["teaching_class_id"] == "TC_XGXK_001"

        # 5. Selected courses
        selected_resp = await client.get("/api/courses/selected")
        assert selected_resp.status_code == 200
        all_response_texts.append(selected_resp.text)
        selected_data = selected_resp.json()
        assert len(selected_data["items"]) >= 1
        assert selected_data["total_credits"] == pytest.approx(5.0)

        # 6. Timetable: verify BOTH teachingTime.do and noArranged.do are paced by >= 2.0s!
        acquires_before = len(limiter.acquire_log)
        timetable_resp = await client.get("/api/courses/timetable")
        assert timetable_resp.status_code == 200
        all_response_texts.append(timetable_resp.text)
        timetable_data = timetable_resp.json()
        assert len(timetable_data["arranged"]) >= 1
        assert len(timetable_data["unarranged"]) >= 1

        timetable_acquires = limiter.acquire_log[acquires_before:]
        assert len(timetable_acquires) == 2
        assert timetable_acquires[0][0] == "interactive"
        assert timetable_acquires[1][0] == "interactive"
        assert timetable_acquires[1][1] - timetable_acquires[0][1] >= 2.0

        # 7. Batches refresh & select
        batches_resp = await client.get("/api/batches", params={"refresh": "true"})
        assert batches_resp.status_code == 200
        all_response_texts.append(batches_resp.text)
        assert len(batches_resp.json()["available_batches"]) == 2

        # 8. Watch item CRUD + retry
        watch_create = await client.post(
            "/api/watch",
            json={
                "teaching_class_id": "TC_XGXK_001",
                "course_number": "GE101",
                "course_name": "云南民族文化赏析",
                "teacher_name": "周琳",
                "course_type_code": "public",
                "teaching_place": "呈贡校区 文汇楼1201",
                "credit": "2.0",
            },
        )
        assert watch_create.status_code == 201
        all_response_texts.append(watch_create.text)
        watch_item = watch_create.json()
        assert watch_item["course_type_code"] == "XGXK"
        assert watch_item["batch_code"] == "2026-2027-1-ROUND2"
        assert watch_item["status"] == "WATCHING"
        item_id = watch_item["id"]

        watch_list = await client.get("/api/watch")
        assert watch_list.status_code == 200
        all_response_texts.append(watch_list.text)
        assert any(item["id"] == item_id for item in watch_list.json()["items"])

        # Mark blocked and verify retry resets to WATCHING; mismatch batch returns 409.
        app.state.runtime.db.update_watch_status(item_id, WatchStatus.BLOCKED, message="test")
        retry_ok = await client.post(f"/api/watch/{item_id}/retry")
        assert retry_ok.status_code == 200
        assert retry_ok.json()["status"] == "WATCHING"
        all_response_texts.append(retry_ok.text)

        stale_item = app.state.runtime.db.upsert_watch_item(
            batch_code="2026-2027-1-ROUND1",
            teaching_class_id="TC_OLD_001",
            course_name="旧轮次课程",
            course_type_code="XGXK",
            status=WatchStatus.STALE_BATCH,
        )
        retry_conflict = await client.post(f"/api/watch/{stale_item.id}/retry")
        assert retry_conflict.status_code == 409
        all_response_texts.append(retry_conflict.text)

        # 9. Settings validation (< 5.0 rejected, 6.0..12.0 accepted and persisted)
        bad_settings = await client.patch(
            "/api/settings",
            json={"poll_interval_min_sec": 3.0, "poll_interval_max_sec": 10.0},
        )
        assert bad_settings.status_code in {400, 422}
        all_response_texts.append(bad_settings.text)

        ok_settings = await client.patch(
            "/api/settings",
            json={"poll_interval_min_sec": 6.0, "poll_interval_max_sec": 12.0},
        )
        assert ok_settings.status_code == 200
        all_response_texts.append(ok_settings.text)
        assert ok_settings.json()["poll_interval_min_sec"] == 6.0
        assert ok_settings.json()["poll_interval_max_sec"] == 12.0
        assert ok_settings.json()["min_request_gap_sec"] == 2.0

        # 10. Monitor start -> pause -> resume -> pause
        start_resp = await client.post("/api/monitor/start")
        assert start_resp.status_code == 200
        all_response_texts.append(start_resp.text)
        assert start_resp.json()["state"] == "RUNNING"

        pause_resp = await client.post("/api/monitor/pause")
        assert pause_resp.status_code == 200
        all_response_texts.append(pause_resp.text)
        assert pause_resp.json()["state"] == "PAUSED_MANUAL"

        resume_resp = await client.post("/api/monitor/resume")
        assert resume_resp.status_code == 200
        all_response_texts.append(resume_resp.text)
        assert resume_resp.json()["state"] == "RUNNING"

        pause_again = await client.post("/api/monitor/pause")
        assert pause_again.status_code == 200
        all_response_texts.append(pause_again.text)
        assert pause_again.json()["state"] == "PAUSED_MANUAL"

        # 11. Auth status & audit logs
        auth_status_resp = await client.get("/api/auth/status")
        assert auth_status_resp.status_code == 200
        all_response_texts.append(auth_status_resp.text)

        logs_resp = await client.get("/api/logs", params={"limit": 200, "level": ""})
        assert logs_resp.status_code == 200
        all_response_texts.append(logs_resp.text)
        assert len(logs_resp.json()["items"]) >= 1

        # 12. Delete watch item
        delete_resp = await client.delete(f"/api/watch/{item_id}")
        assert delete_resp.status_code == 200
        assert delete_resp.json() == {"ok": True, "id": item_id}
        all_response_texts.append(delete_resp.text)

        # 13. Logout pauses monitor and clears session
        logout_resp = await client.post("/api/auth/logout")
        assert logout_resp.status_code == 200
        assert logout_resp.json()["state"] == "LOGGED_OUT"
        all_response_texts.append(logout_resp.text)

        # Verify ZERO secrets appeared anywhere in any HTTP response or DB log!
        combined_responses = "\n".join(all_response_texts)
        db_logs = app.state.runtime.db.list_logs(limit=500)
        combined_logs = "\n".join(
            f"{row.message} {row.details_json}" for row in db_logs
        )
        for secret in secret_values:
            assert secret not in combined_responses
            assert secret not in combined_logs


async def test_mock_admin_routes_only_mounted_in_mock_mode(
    clean_ynu_env: None,
    tmp_path: Path,
) -> None:
    mock_cfg = AppConfig(data_dir=tmp_path / "mock_data", mock=True)
    async with (
        _running_app(mock_cfg, rate_limiter=_RecordingRateLimiter()) as mock_app,
        _make_client(mock_app) as client,
    ):
        resp = await client.get("/_mock/state")
        assert resp.status_code == 200
        assert "active_batch_code" in resp.json()

    real_cfg = AppConfig(data_dir=tmp_path / "real_data", mock=False)
    async with _running_app(real_cfg, rate_limiter=_RecordingRateLimiter()) as real_app:
        assert real_app.state.runtime.mock_state is None
        async with _make_client(real_app) as client:
            resp = await client.get("/_mock/state")
            assert resp.status_code == 404


async def test_sse_events_streams_initial_snapshot_and_live_updates(
    clean_ynu_env: None,
    tmp_data_dir: Path,
) -> None:
    config = AppConfig(data_dir=tmp_data_dir, mock=True)
    async with _running_app(
        config,
        rate_limiter=_RecordingRateLimiter(),
        sse_keepalive_sec=0.03,
    ) as app:
        async def _publish_and_close() -> None:
            # Wait past at least one keepalive tick to ensure EventSubscription stays attached.
            await asyncio.sleep(0.08)
            app.state.runtime.event_bus.publish_event(
                "watch_updated",
                {"teaching_class_id": "TC_XGXK_001", "status": "WATCHING"},
            )
            await asyncio.sleep(0.05)
            app.state.runtime.event_bus.close()

        producer = asyncio.create_task(_publish_and_close())
        try:
            async with _make_client(app) as client, client.stream("GET", "/api/events") as resp:
                assert resp.status_code == 200
                assert resp.headers["content-type"].startswith("text/event-stream")
                chunks = [line async for line in resp.aiter_lines()]
        finally:
            await producer

        raw_sse = "\n".join(chunks)
        assert "event: snapshot" in raw_sse
        assert ": keepalive" in raw_sse
        assert "event: watch_updated" in raw_sse

        data_lines = [line[len("data: ") :] for line in chunks if line.startswith("data: ")]
        parsed = [json.loads(line) for line in data_lines]
        assert parsed[0]["type"] == "snapshot"
        assert "session" in parsed[0]["payload"]
        assert "monitor" in parsed[0]["payload"]
        assert any(
            evt["type"] == "watch_updated"
            and evt["payload"]["teaching_class_id"] == "TC_XGXK_001"
            for evt in parsed[1:]
        )


async def test_settings_persist_across_restart_and_batches_select_errors(
    clean_ynu_env: None,
    tmp_data_dir: Path,
) -> None:
    config = AppConfig(data_dir=tmp_data_dir, mock=True, lan=False)
    async with _running_app(config, rate_limiter=_RecordingRateLimiter()) as app:
        assert app.state.runtime.security.pin is None
        async with _make_client(app) as client:
            await _login_via_api(client)

            missing_batch = await client.post(
                "/api/batches/select",
                json={"batch_code": "NONEXISTENT-BATCH"},
            )
            assert missing_batch.status_code == 404

            valid_batch = await client.post(
                "/api/batches/select",
                json={"batch_code": "2026-2027-1-ROUND1"},
            )
            assert valid_batch.status_code == 200
            assert valid_batch.json()["batch_code"] == "2026-2027-1-ROUND1"

            patch_resp = await client.patch(
                "/api/settings",
                json={"poll_interval_min_sec": 7.5, "poll_interval_max_sec": 14.5},
            )
            assert patch_resp.status_code == 200

    # Restart app with same data_dir and verify persisted poll intervals are restored.
    async with _running_app(config) as restarted_app, _make_client(restarted_app) as client:
        settings_resp = await client.get("/api/settings")
        assert settings_resp.status_code == 200
        assert settings_resp.json()["poll_interval_min_sec"] == 7.5
        assert settings_resp.json()["poll_interval_max_sec"] == 14.5


async def test_lan_ephemeral_pin_generation_and_tampered_cookie_rejected(
    clean_ynu_env: None,
    tmp_data_dir: Path,
) -> None:
    config = AppConfig(data_dir=tmp_data_dir, mock=True, lan=True)
    async with _running_app(config, rate_limiter=_RecordingRateLimiter()) as app:
        generated_pin = app.state.runtime.security.pin
        assert generated_pin is not None
        assert len(generated_pin) == 6
        assert generated_pin.isdigit()

        async with _make_client(
            app,
            client_ip="192.168.1.99",
            base_url="http://192.168.1.10:8765",
        ) as remote:
            tampered = await remote.get(
                "/api/auth/status",
                headers={
                    "Cookie": "ynu_lan_session=v1." + ("a" * 32) + "." + ("0" * 64),
                },
            )
            assert tampered.status_code == 401

            traversal = await remote.get("/static/../api/auth/status")
            assert traversal.status_code == 401


async def test_dns_rebinding_blocked_in_lan_and_lan_readonly_modes(
    clean_ynu_env: None,
    tmp_path: Path,
) -> None:
    # In --lan mode, a loopback client with a DNS-rebound Host header MUST NOT bypass PIN!
    lan_cfg = AppConfig(data_dir=tmp_path / "lan_rebind", mock=True, lan=True, lan_readonly=False)
    async with _running_app(
        lan_cfg,
        lan_pin="112233",
        rate_limiter=_RecordingRateLimiter(),
    ) as app, _make_client(app, client_ip="127.0.0.1") as rebound_client:
        rebound_headers = {"Host": "evil.example.com:8765"}

        status_resp = await rebound_client.get(
            "/api/lan-auth/status",
            headers=rebound_headers,
        )
        assert status_resp.status_code == 200
        assert status_resp.json() == {
            "lan_enabled": True,
            "lan_readonly": False,
            "is_loopback": False,
            "authenticated": False,
        }

        assert (
            await rebound_client.get("/api/auth/status", headers=rebound_headers)
        ).status_code == 401
        assert (
            await rebound_client.post(
                "/api/watch",
                headers=rebound_headers,
                json={
                    "teaching_class_id": "TC_XGXK_001",
                    "course_name": "云南民族文化赏析",
                    "course_type_code": "XGXK",
                },
            )
        ).status_code == 401

        # Non-dict JSON body on /api/lan-auth returns 422 without echoing secret string.
        bad_pin_body = await rebound_client.post(
            "/api/lan-auth",
            content=b'"MySuperSecretPwd999"',
            headers={**rebound_headers, "Content-Type": "application/json"},
        )
        assert bad_pin_body.status_code == 422
        assert "MySuperSecretPwd999" not in bad_pin_body.text

    # In --lan-readonly mode, DNS-rebound loopback client MUST NOT bypass write protection
    # even if it somehow obtained a valid PIN cookie.
    ro_cfg = AppConfig(data_dir=tmp_path / "ro_rebind", mock=True, lan_readonly=True)
    async with _running_app(
        ro_cfg,
        lan_pin="445566",
        rate_limiter=_RecordingRateLimiter(),
    ) as ro_app, _make_client(ro_app, client_ip="127.0.0.1") as rebound_ro:
        rebound_headers = {"Host": "evil.example.com:8765"}
        assert (
            await rebound_ro.post(
                "/api/lan-auth",
                headers=rebound_headers,
                json={"pin": "445566"},
            )
        ).status_code == 200
        assert (
            await rebound_ro.get("/api/auth/status", headers=rebound_headers)
        ).status_code == 200
        assert (
            await rebound_ro.post(
                "/api/auth/login",
                headers=rebound_headers,
                json={
                    "challenge_id": "fake",
                    "student_code": "20231001001",
                    "password": "x",
                    "verify_code": "1234",
                },
            )
        ).status_code == 403
        assert (
            await rebound_ro.post(
                "/api/watch",
                headers=rebound_headers,
                json={
                    "teaching_class_id": "TC_XGXK_001",
                    "course_name": "云南民族文化赏析",
                    "course_type_code": "XGXK",
                },
            )
        ).status_code == 403


async def test_local_mode_blocks_non_loopback_client_and_malformed_host_headers(
    clean_ynu_env: None,
    tmp_path: Path,
) -> None:
    local_cfg = AppConfig(data_dir=tmp_path / "local_sec", mock=True, lan=False)
    async with _running_app(local_cfg, rate_limiter=_RecordingRateLimiter()) as app:
        # Non-loopback peer IP rejected with 403 in local-only mode even with valid Host!
        async with _make_client(
            app,
            client_ip="192.168.1.99",
            base_url="http://127.0.0.1:8765",
        ) as remote_in_local:
            resp = await remote_in_local.get(
                "/api/auth/status",
                headers={"Host": "127.0.0.1:8765"},
            )
            assert resp.status_code == 403

        # Malformed Host headers (missing, duplicate, non-ASCII superscript ports) -> 403, not 500!
        malformed_header_cases = [
            [],  # Missing Host
            [(b"host", b"127.0.0.1:8765"), (b"host", b"evil.example.com")],  # Duplicate Host
            [(b"host", b"127.0.0.1:\xb2")],  # Latin-1 superscript digit ²
            [(b"host", b"[::1]:\xb3")],  # Latin-1 superscript digit ³ on IPv6
        ]
        for hdrs in malformed_header_cases:
            status_code, _ = await _send_raw_asgi_http(app, headers=hdrs)
            assert status_code == 403

    # Also verify malformed superscript-port Host header returns 403 (never 500) in LAN mode.
    lan_cfg = AppConfig(data_dir=tmp_path / "lan_sec", mock=True, lan=True)
    async with _running_app(
        lan_cfg,
        lan_pin="123456",
        rate_limiter=_RecordingRateLimiter(),
    ) as lan_app:
        status_code, _ = await _send_raw_asgi_http(
            lan_app,
            headers=[(b"host", b"127.0.0.1:\xb2")],
        )
        assert status_code == 403


def test_cli_argument_parsing_and_banner(
    clean_ynu_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    parser = build_parser()

    defaults = parser.parse_args([])
    assert defaults.port is None
    assert defaults.lan is False
    assert defaults.lan_readonly is False
    assert defaults.mock is False
    assert defaults.no_browser is False
    assert defaults.data_dir is None
    default_cfg = config_from_args(defaults)
    assert default_cfg.host == "127.0.0.1"
    assert default_cfg.port == 8765
    assert default_cfg.lan is False

    # YNU_ASSIST_PORT is respected when --port is omitted.
    monkeypatch.setenv("YNU_ASSIST_PORT", "9123")
    env_port_cfg = config_from_args(parser.parse_args([]))
    assert env_port_cfg.port == 9123
    monkeypatch.delenv("YNU_ASSIST_PORT")

    # Non-loopback --host without --lan / --lan-readonly is rejected.
    with pytest.raises(ValueError, match="--lan"):
        config_from_args(parser.parse_args(["--host", "0.0.0.0"]))

    monkeypatch.setenv("YNU_ASSIST_HOST", "0.0.0.0")
    with pytest.raises(ValueError, match="--lan"):
        config_from_args(parser.parse_args([]))
    monkeypatch.delenv("YNU_ASSIST_HOST")

    lan_defaults = config_from_args(parser.parse_args(["--lan"]))
    assert lan_defaults.host == "0.0.0.0"
    assert lan_defaults.lan is True
    assert lan_defaults.lan_readonly is False

    lan_ro_defaults = config_from_args(parser.parse_args(["--lan-readonly"]))
    assert lan_ro_defaults.host == "0.0.0.0"
    assert lan_ro_defaults.lan is True
    assert lan_ro_defaults.lan_readonly is True

    parsed = parser.parse_args(
        [
            "--host",
            "0.0.0.0",
            "--port",
            "9000",
            "--lan",
            "--lan-readonly",
            "--mock",
            "--no-browser",
            "--base-url",
            "https://xk.ynu.edu.cn",
            "--data-dir",
            str(tmp_path / "custom_data"),
        ]
    )
    assert parsed.host == "0.0.0.0"
    assert parsed.port == 9000
    assert parsed.lan is True
    assert parsed.lan_readonly is True
    assert parsed.mock is True
    assert parsed.no_browser is True
    assert parsed.base_url == "https://xk.ynu.edu.cn"
    assert parsed.data_dir == tmp_path / "custom_data"

    local_cfg = AppConfig(data_dir=tmp_path / "local", mock=False, lan=False)
    local_banner = format_startup_banner(local_cfg, lan_pin="999888", os_name="Darwin")
    assert "http://127.0.0.1:8765" in local_banner
    assert "caffeinate -di" in local_banner
    assert "999888" not in local_banner

    lan_cfg = AppConfig(data_dir=tmp_path / "lan", mock=True, lan=True, lan_readonly=True)
    lan_banner = format_startup_banner(
        lan_cfg,
        lan_pin="135790",
        lan_ip="192.168.1.25",
        os_name="Darwin",
    )
    assert "http://127.0.0.1:8765" in lan_banner
    assert "http://192.168.1.25:8765" in lan_banner
    assert "135790" in lan_banner
    assert "私人 Wi-Fi" in lan_banner
    assert "--mock" in lan_banner
    assert "只读" in lan_banner


def test_cli_main_graceful_exit_and_detect_lan_ipv4(
    clean_ynu_env: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_data_dir: Path,
) -> None:
    captured: dict[str, Any] = {}

    def _fake_server_run(self: GracefulUvicornServer, sockets: Any = None) -> None:
        captured["server"] = self
        captured["config"] = self.config
        app = self.config.app
        assert hasattr(app, "state")
        runtime = app.state.runtime
        assert runtime.event_bus.is_closed is False
        # Simulate Ctrl+C (SIGINT) and verify EventBus closes immediately for SSE streams.
        self.handle_exit(signal.SIGINT, None)
        assert runtime.event_bus.is_closed is True
        assert self.should_exit is True
        # Clean up resources since lifespan did not run under monkeypatched run().
        asyncio.run(runtime.client.aclose())
        runtime.db.close()

    monkeypatch.setattr(uvicorn.Server, "run", _fake_server_run)

    cli_main(["--no-browser", "--mock", "--data-dir", str(tmp_data_dir)])

    assert isinstance(captured["server"], GracefulUvicornServer)
    assert captured["config"].host == "127.0.0.1"
    assert captured["config"].port == 8765
    assert captured["config"].proxy_headers is False
    assert captured["config"].timeout_graceful_shutdown == 3

    stdout = capsys.readouterr().out
    assert "http://127.0.0.1:8765" in stdout
    assert "--mock" in stdout

    # detect_lan_ipv4(): mocked UDP socket and OSError fallback
    class _FakeSocket:
        def __enter__(self) -> _FakeSocket:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def connect(self, _addr: tuple[str, int]) -> None:
            return None

        def getsockname(self) -> tuple[str, int]:
            return ("192.168.50.12", 51234)

    monkeypatch.setattr(socket, "socket", lambda *a, **kw: _FakeSocket())
    assert detect_lan_ipv4() == "192.168.50.12"

    def _raise_oserror(*_a: object, **_kw: object) -> Any:
        raise OSError("network unreachable")

    monkeypatch.setattr(socket, "socket", _raise_oserror)
    assert detect_lan_ipv4() == "127.0.0.1"


async def test_watch_create_rejects_blocked_retired_confirmed_and_recovers_via_retry(
    clean_ynu_env: None,
    tmp_data_dir: Path,
) -> None:
    cfg = AppConfig(data_dir=tmp_data_dir, mock=True, lan=False)
    limiter = _RecordingRateLimiter()
    async with _running_app(cfg, rate_limiter=limiter) as app, _make_client(app) as client:
        await _login_via_api(client)
        payload = {
            "teaching_class_id": "TC_XGXK_001",
            "course_number": "GE101",
            "course_name": "云南民族文化赏析",
            "teacher_name": "周琳",
            "course_type_code": "XGXK",
            "teaching_place": "呈贡校区 文汇楼1201",
            "credit": "2.0",
        }
        created = await client.post("/api/watch", json=payload)
        assert created.status_code == 201
        item_id = int(created.json()["id"])

        db = app.state.runtime.db

        def _watch_added_count() -> int:
            return sum(1 for row in db.list_logs(limit=200) if row.event_type == "watch_added")

        initial_added_logs = _watch_added_count()
        assert initial_added_logs == 1

        # 1. BLOCKED item: POST /api/watch returns 409 without false audit log; retry recovers.
        db.update_watch_status(item_id, WatchStatus.BLOCKED, message="学分超限")
        blocked_resp = await client.post("/api/watch", json=payload)
        assert blocked_resp.status_code == 409
        blocked_detail = blocked_resp.json()["detail"]
        assert "恢复监控" in blocked_detail or "重试" in blocked_detail
        item_after_blocked = db.get_watch_item(item_id)
        assert item_after_blocked is not None
        assert item_after_blocked.status == WatchStatus.BLOCKED
        assert _watch_added_count() == initial_added_logs

        retry_from_blocked = await client.post(f"/api/watch/{item_id}/retry")
        assert retry_from_blocked.status_code == 200
        assert retry_from_blocked.json()["status"] == "WATCHING"

        # 2. RETIRED_BY_CONFLICT item: POST /api/watch returns 409; retry recovers.
        db.update_watch_status(item_id, WatchStatus.RETIRED_BY_CONFLICT, message="同组已停")
        retired_resp = await client.post("/api/watch", json=payload)
        assert retired_resp.status_code == 409
        retired_detail = retired_resp.json()["detail"]
        assert "恢复监控" in retired_detail or "重试" in retired_detail
        item_after_retired = db.get_watch_item(item_id)
        assert item_after_retired is not None
        assert item_after_retired.status == WatchStatus.RETIRED_BY_CONFLICT
        assert _watch_added_count() == initial_added_logs

        retry_from_retired = await client.post(f"/api/watch/{item_id}/retry")
        assert retry_from_retired.status_code == 200
        assert retry_from_retired.json()["status"] == "WATCHING"

        # 3. CONFIRMED item: POST /api/watch returns 409 without false audit log.
        db.update_watch_status(item_id, WatchStatus.CONFIRMED, message="已核实选课成功")
        confirmed_resp = await client.post("/api/watch", json=payload)
        assert confirmed_resp.status_code == 409
        assert "已抢到" in confirmed_resp.json()["detail"]
        item_after_confirmed = db.get_watch_item(item_id)
        assert item_after_confirmed is not None
        assert item_after_confirmed.status == WatchStatus.CONFIRMED
        assert _watch_added_count() == initial_added_logs


async def test_account_switch_via_login_pauses_running_monitor(
    clean_ynu_env: None,
    tmp_data_dir: Path,
) -> None:
    cfg = AppConfig(data_dir=tmp_data_dir, mock=True, lan=False)
    limiter = _RecordingRateLimiter()
    async with _running_app(cfg, rate_limiter=limiter) as app, _make_client(app) as client:
        snap_a = await _login_via_api(client, student_code="20231001001")
        assert snap_a["student_code"] == "20231001001"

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

        start_resp = await client.post("/api/monitor/start")
        assert start_resp.status_code == 200
        assert start_resp.json()["state"] == "RUNNING"

        # Switch directly to Student B via POST /api/auth/login without logging out first.
        snap_b = await _login_via_api(client, student_code="20231002002")
        assert snap_b["student_code"] == "20231002002"

        mon_status = await client.get("/api/monitor/status")
        assert mon_status.status_code == 200
        mon_data = mon_status.json()
        assert mon_data["state"] == "PAUSED_MANUAL"
        assert "切换账号" in mon_data["pause_reason"]

        logs = app.state.runtime.db.list_logs(limit=50)
        assert any(row.event_type == "account_switch" and row.level == "WARN" for row in logs)


async def test_lifespan_prunes_logs_wires_heartbeat_guard_and_hardens_cli_security(
    clean_ynu_env: None,
    tmp_data_dir: Path,
) -> None:
    # Seed an ancient (> 7 days) audit log row before booting the app.
    pre_db = StateDB(tmp_data_dir / "state.db")
    pre_db.init_schema()
    try:
        old_ts = (datetime.now(UTC) - timedelta(days=10)).isoformat()
        with contextlib.closing(sqlite3.connect(tmp_data_dir / "state.db")) as conn, conn:
            conn.execute(
                """
                INSERT INTO audit_logs (
                    ts, level, event_type, teaching_class_id, message, details_json
                )
                VALUES (?, 'INFO', 'ANCIENT_TEST', NULL, 'must be pruned', '{}')
                """,
                (old_ts,),
            )
    finally:
        pre_db.close()

    cfg = AppConfig(data_dir=tmp_data_dir, mock=True, lan=False)
    limiter = _RecordingRateLimiter()
    async with _running_app(cfg, rate_limiter=limiter) as app:
        runtime = app.state.runtime
        # 1. Ancient audit log pruned during lifespan startup.
        logs = runtime.db.list_logs(limit=50)
        assert not any(row.event_type == "ANCIENT_TEST" for row in logs)

        # 2. SessionManager shares RateLimiter and skips heartbeat on rate limits.
        assert runtime.session_manager._rate_limiter is limiter
        assert runtime.session_manager._should_skip_heartbeat() is False
        limiter.record_rate_limit()
        assert runtime.session_manager._should_skip_heartbeat() is True
        limiter.record_success()
        assert runtime.session_manager._should_skip_heartbeat() is False

        runtime.monitor._state = MonitorState.PAUSED_RATE_LIMITED
        assert runtime.session_manager._should_skip_heartbeat() is True
        runtime.monitor._state = MonitorState.IDLE
        assert runtime.session_manager._should_skip_heartbeat() is False

        # 3. Overlong Host port (> 5 digits, e.g. 5000 digits) returns 403 without ValueError.
        huge_port_host = b"127.0.0.1:" + (b"9" * 5000)
        status_code, _ = await _send_raw_asgi_http(
            app,
            headers=[(b"host", huge_port_host)],
        )
        assert status_code == 403

    # 4. --host testclient is rejected without --lan.
    parser = build_parser()
    with pytest.raises(ValueError, match="--lan"):
        config_from_args(parser.parse_args(["--host", "testclient"]))

    # 5. GracefulUvicornServer.handle_exit still sets should_exit even if event_bus.close raises.
    class _BrokenBus:
        def close(self) -> None:
            raise RuntimeError("boom")

    uv_cfg = uvicorn.Config(app=lambda *a: None, host="127.0.0.1", port=8765)
    srv = GracefulUvicornServer(uv_cfg, _BrokenBus())  # type: ignore[arg-type]
    srv.handle_exit(signal.SIGINT, None)
    assert srv.should_exit is True


async def test_security_headers_body_cap_csrf_origin_and_lan_flood_guard(
    clean_ynu_env: None,
    tmp_data_dir: Path,
) -> None:
    cfg = AppConfig(data_dir=tmp_data_dir, mock=True, lan=False)
    limiter = _RecordingRateLimiter()
    async with _running_app(cfg, rate_limiter=limiter) as app:
        async with _make_client(app) as client:
            # 1. Security headers present on HTML and JSON responses
            html_resp = await client.get("/")
            assert html_resp.status_code == 200
            for raw_name, raw_expected in SECURITY_RESPONSE_HEADERS:
                assert html_resp.headers.get(raw_name.decode("ascii")) == raw_expected.decode(
                    "ascii"
                )

            json_resp = await client.get("/api/health")
            assert json_resp.status_code == 200
            assert json_resp.headers.get("x-frame-options") == "DENY"
            assert json_resp.headers.get("x-content-type-options") == "nosniff"
            assert "default-src 'self'" in json_resp.headers.get("content-security-policy", "")

            # 2. Cross-origin Origin header rejected on state-changing requests (CSRF defense)
            bad_origin = await client.post(
                "/api/monitor/pause",
                headers={"Origin": "https://evil.example"},
                json={"reason": "csrf"},
            )
            assert bad_origin.status_code == 403

            # Same-origin Origin header succeeds
            good_origin = await client.post(
                "/api/monitor/pause",
                headers={"Origin": "http://127.0.0.1:8765"},
                json={"reason": "same-origin"},
            )
            assert good_origin.status_code == 200

            # 3. Oversized request body (> 64 KiB) rejected with 413 via Content-Length
            oversized = await client.post(
                "/api/monitor/pause",
                content=b'{"reason":"' + (b"a" * 70_000) + b'"}',
                headers={"Content-Type": "application/json"},
            )
            assert oversized.status_code == 413

        # 4. Oversized streamed request body without Content-Length also returns 413
        chunks = [b"x" * 20_000 for _ in range(5)]
        chunk_idx = 0

        async def _chunked_receive() -> dict[str, Any]:
            nonlocal chunk_idx
            if chunk_idx < len(chunks):
                body_part = chunks[chunk_idx]
                chunk_idx += 1
                return {
                    "type": "http.request",
                    "body": body_part,
                    "more_body": chunk_idx < len(chunks),
                }
            return {"type": "http.request", "body": b"", "more_body": False}

        captured_status = 0

        async def _capture_send(message: dict[str, Any]) -> None:
            nonlocal captured_status
            if message["type"] == "http.response.start":
                captured_status = int(message["status"])

        await app(
            {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/api/monitor/pause",
                "raw_path": b"/api/monitor/pause",
                "query_string": b"",
                "headers": [
                    (b"host", b"127.0.0.1:8765"),
                    (b"content-type", b"application/json"),
                ],
                "client": ("127.0.0.1", 54321),
                "server": ("127.0.0.1", 8765),
            },
            _chunked_receive,
            _capture_send,
        )
        assert captured_status == 413

    # 5. Non-loopback LAN flood guard caps requests per minute with 429 + Retry-After
    now = 500.0
    lan_cfg = AppConfig(
        data_dir=tmp_data_dir,
        mock=True,
        lan=True,
        host="0.0.0.0",
    )
    tight_guard = LanAuthGuard(lan_cfg, pin="654321", clock=lambda: now, max_lan_rpm=10)

    async def _ok_app(scope: Any, receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b'{"ok":true}'})

    mw = SecurityMiddleware(_ok_app, tight_guard)
    lan_headers = [(b"host", b"192.168.1.20:8765")]
    for _ in range(10):
        code, _ = await _send_raw_asgi_http(
            mw,
            path="/api/lan-auth/status",
            headers=lan_headers,
            client=("192.168.1.88", 50000),
        )
        assert code == 200

    blocked_code, blocked_body = await _send_raw_asgi_http(
        mw,
        path="/api/lan-auth/status",
        headers=lan_headers,
        client=("192.168.1.88", 50000),
    )
    assert blocked_code == 429
    assert "过于频繁" in blocked_body.decode("utf-8")

    # Loopback client is unaffected by non-loopback LAN IP flood limit
    local_code, _ = await _send_raw_asgi_http(
        mw,
        path="/api/lan-auth/status",
        headers=[(b"host", b"127.0.0.1:8765")],
        client=("127.0.0.1", 50001),
    )
    assert local_code == 200


async def test_health_search_cache_watch_cap_ergonomics_gzip_and_sse_limit(
    clean_ynu_env: None,
    tmp_data_dir: Path,
) -> None:
    cfg = AppConfig(data_dir=tmp_data_dir, mock=True, lan=False)
    limiter = _RecordingRateLimiter()
    async with _running_app(cfg, rate_limiter=limiter) as app:
        runtime = app.state.runtime
        async with _make_client(app) as client:
            await _login_via_api(client)

            # 1. /api/health & /api/settings expose safety guardrails
            health = (await client.get("/api/health")).json()
            assert health["ok"] is True
            assert health["mode"] == "mock"
            assert health["max_active_watch_items"] == MAX_ACTIVE_WATCH_ITEMS
            assert health["max_sse_subscribers"] == runtime.event_bus.max_subscribers
            assert health["safety"]["max_requests_per_minute"] == 20

            settings = (await client.get("/api/settings")).json()
            assert settings["max_requests_per_minute"] == 20
            assert settings["max_active_watch_items"] == MAX_ACTIVE_WATCH_ITEMS

            # 2. Search cache avoids redundant upstream calls until force_refresh=true
            before_acquires = len(limiter.acquire_log)
            r1 = await client.get(
                "/api/courses/search",
                params={"course_type": "TJKC", "keyword": ""},
            )
            assert r1.status_code == 200
            after_first = len(limiter.acquire_log)
            assert after_first == before_acquires + 1

            r2 = await client.get(
                "/api/courses/search",
                params={"course_type": "TJKC", "keyword": ""},
            )
            assert r2.status_code == 200
            assert len(limiter.acquire_log) == after_first  # served from 8s cache

            r3 = await client.get(
                "/api/courses/search",
                params={"course_type": "TJKC", "keyword": "", "force_refresh": "true"},
            )
            assert r3.status_code == 200
            assert len(limiter.acquire_log) == after_first + 1

            # 3. Active watch-item cap enforced at MAX_ACTIVE_WATCH_ITEMS (12)
            created_ids: list[int] = []
            for idx in range(MAX_ACTIVE_WATCH_ITEMS):
                w = await client.post(
                    "/api/watch",
                    json={
                        "teaching_class_id": f"TC_CAP_{idx:02d}",
                        "course_name": f"容量测试课程 {idx}",
                        "course_type_code": "XGXK",
                    },
                )
                assert w.status_code == 201
                created_ids.append(w.json()["id"])

            over_cap = await client.post(
                "/api/watch",
                json={
                    "teaching_class_id": "TC_CAP_OVER",
                    "course_name": "超限课程",
                    "course_type_code": "XGXK",
                },
            )
            assert over_cap.status_code == 409

            # 4. PATCH conflict group, POST reorder, and POST cleanup work end-to-end
            patch_resp = await client.patch(
                f"/api/watch/{created_ids[0]}",
                json={"conflict_group_id": "备选A组"},
            )
            assert patch_resp.status_code == 200
            assert patch_resp.json()["conflict_group_id"] == "备选A组"

            reversed_ids = list(reversed(created_ids))
            reorder_resp = await client.post(
                "/api/watch/reorder",
                json={"item_ids": reversed_ids},
            )
            assert reorder_resp.status_code == 200
            assert [it["id"] for it in reorder_resp.json()["items"]] == reversed_ids

            runtime.db.update_watch_status(created_ids[0], WatchStatus.BLOCKED, message="不可选")
            cleanup_resp = await client.post("/api/watch/cleanup")
            assert cleanup_resp.status_code == 200
            assert cleanup_resp.json()["removed_count"] == 1

            # 5. GZip compresses large static assets while leaving SSE uncompressed
            css_resp = await client.get(
                "/static/app.css",
                headers={"Accept-Encoding": "gzip"},
            )
            assert css_resp.status_code == 200
            assert css_resp.headers.get("content-encoding") == "gzip"

            # 6. Exhausting EventBus subscriber cap returns HTTP 503 on /api/events
            held_subs = [
                runtime.event_bus.subscribe()
                for _ in range(runtime.event_bus.max_subscribers)
            ]
            try:
                overflow_sse = await client.get("/api/events")
                assert overflow_sse.status_code == 503
            finally:
                for sub in held_subs:
                    await sub.aclose()


async def test_scheduled_start_ignore_wait_retry_restore_and_heartbeat_window_policy(
    clean_ynu_env: None,
    tmp_data_dir: Path,
) -> None:
    cfg = AppConfig(data_dir=tmp_data_dir, mock=True, lan=False)
    limiter = _RecordingRateLimiter()
    async with _running_app(cfg, rate_limiter=limiter) as app:
        runtime = app.state.runtime
        async with _make_client(app) as client:
            await _login_via_api(client)
            w_resp = await client.post(
                "/api/watch",
                json={
                    "teaching_class_id": "TC_TJKC_001",
                    "course_name": "数据结构与算法",
                    "course_type_code": "TJKC",
                },
            )
            assert w_resp.status_code == 201

            # 1. Scheduled start enters WAITING_WINDOW; heartbeat stays enabled during window wait
            future_iso = (datetime.now(UTC) + timedelta(minutes=20)).isoformat()
            start_resp = await client.post(
                "/api/monitor/start",
                json={"scheduled_start_at": future_iso, "auto_wait_batch_open": False},
            )
            assert start_resp.status_code == 200
            start_data = start_resp.json()
            assert start_data["state"] == "WAITING_WINDOW"
            assert start_data["window_opens_at"] is not None
            assert runtime.session_manager._should_skip_heartbeat() is False

            # 2. Heartbeat skips during WAITING_UPSTREAM (outage) to avoid piling onto crashes
            runtime.monitor._state = MonitorState.WAITING_UPSTREAM
            assert runtime.session_manager._should_skip_heartbeat() is True
            runtime.monitor._state = MonitorState.WAITING_WINDOW

            # 3. ignore_window_wait=True switches immediately to RUNNING
            skip_resp = await client.post(
                "/api/monitor/start",
                json={"ignore_window_wait": True},
            )
            assert skip_resp.status_code == 200
            assert skip_resp.json()["state"] == "RUNNING"
            assert skip_resp.json()["window_opens_at"] is None
            await client.post("/api/monitor/pause", json={"reason": "test stop"})

            # 4. POST /api/auth/retry-restore recovers persisted session after transient outage
            assert runtime.mock_state is not None
            runtime.mock_state.set_server_error_responses(1, mode="503")
            failed_restore = await runtime.session_manager.restore_from_disk()
            assert failed_restore.state.value == "EXPIRED"
            # session.json was preserved on disk because the failure was transient 503
            assert runtime.session_store.load() is not None

            retry_resp = await client.post("/api/auth/retry-restore")
            assert retry_resp.status_code == 200
            assert retry_resp.json()["state"] == "ACTIVE"


async def test_keep_awake_manager_and_runtime_webui_control_apis(
    clean_ynu_env: None,
    tmp_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. KeepAwakeManager unit tests for macOS, Windows, and Linux (fully mocked, no side effects)
    class _FakeProc:
        def __init__(self) -> None:
            self.alive = True
            self.terminated = False

        def poll(self) -> int | None:
            return None if self.alive else 0

        def terminate(self) -> None:
            self.terminated = True
            self.alive = False

        def wait(self, timeout: float | None = None) -> int:
            self.alive = False
            return 0

        def kill(self) -> None:
            self.alive = False

    spawned_cmds: list[list[str]] = []
    fake_proc = _FakeProc()

    def _fake_popen(cmd: list[str], **_kwargs: Any) -> _FakeProc:
        spawned_cmds.append(cmd)
        return fake_proc

    mac_ka = KeepAwakeManager(
        os_name="Darwin",
        which=lambda name: "/usr/bin/caffeinate" if name == "caffeinate" else None,
        popen=_fake_popen,
    )
    assert mac_ka.status().supported is True
    assert mac_ka.status().active is False
    st_on = mac_ka.start()
    assert st_on.active is True
    assert st_on.method == "caffeinate"
    assert spawned_cmds and spawned_cmds[0][:3] == ["/usr/bin/caffeinate", "-di", "-w"]
    st_off = mac_ka.stop()
    assert st_off.active is False
    assert fake_proc.terminated is True

    win_calls: list[int] = []

    def _fake_win_set(flags: int) -> int:
        win_calls.append(flags)
        return 1

    win_ka = KeepAwakeManager(
        os_name="Windows",
        win_set_state=_fake_win_set,
    )
    assert win_ka.start().active is True
    assert win_calls == [0x80000001]
    assert win_ka.stop().active is False
    assert win_calls == [0x80000001, 0x80000000]

    linux_missing = KeepAwakeManager(os_name="Linux", which=lambda _name: None)
    assert linux_missing.status().supported is False
    assert linux_missing.start().active is False

    # 2. resolve_static_dir supports PyInstaller _MEIPASS bundle path
    fake_bundle = tmp_data_dir / "bundle"
    bundled_static = fake_bundle / "ynu_course_assistant" / "web" / "static"
    bundled_static.mkdir(parents=True)
    monkeypatch.setattr("sys._MEIPASS", str(fake_bundle), raising=False)
    assert resolve_static_dir() == bundled_static
    monkeypatch.delattr("sys._MEIPASS", raising=False)
    assert resolve_static_dir().name == "static"

    # 3. Live Web UI mode switching (real -> mock -> real), keep-awake toggle, and shutdown API
    shutdown_called = False

    def _on_shutdown() -> None:
        nonlocal shutdown_called
        shutdown_called = True

    fake_ka = KeepAwakeManager(
        os_name="Windows",
        win_set_state=lambda _flags: 1,
    )
    real_cfg = AppConfig(data_dir=tmp_data_dir, mock=False, lan=False)
    app = create_app(
        real_cfg,
        rate_limiter=_RecordingRateLimiter(),
        keep_awake_manager=fake_ka,
        local_url="http://127.0.0.1:8765",
        shutdown_callback=_on_shutdown,
    )
    async with app.router.lifespan_context(app), _make_client(app) as client:
        # Persist a real session.json to confirm mock toggle never overwrites real credentials
        app.state.runtime.session_store.save(
            StoredSession(student_code="20239990001", token="real-tok-keep")
        )

        # In real mode, /_mock/* returns 404
        assert (await client.get("/_mock/state")).status_code == 404

        info_real = (await client.get("/api/runtime/info")).json()
        assert info_real["mode"] == "real"
        assert info_real["can_switch_mode"] is True
        assert info_real["can_shutdown"] is True
        assert info_real["lan_pin"] is None
        assert info_real["keep_awake"]["active"] is False

        # Toggle keep-awake ON and OFF via Web UI API
        ka_on = (await client.post("/api/runtime/keep-awake", json={"enabled": True})).json()
        assert ka_on["active"] is True
        ka_off = (await client.post("/api/runtime/keep-awake", json={"enabled": False})).json()
        assert ka_off["active"] is False

        # Live switch to mock mode without restarting server
        sw_mock = await client.post("/api/runtime/mode", json={"mock": True})
        assert sw_mock.status_code == 200
        assert sw_mock.json()["mode"] == "mock"
        assert (await client.get("/_mock/state")).status_code == 200
        pf_mock = (await client.get("/api/preflight")).json()
        assert pf_mock["mode"] == "mock"
        assert pf_mock["ready_for_login"] is True

        # Switch back to real mode: /_mock/* returns 404 again and real session.json survived!
        sw_real = await client.post("/api/runtime/mode", json={"mock": False})
        assert sw_real.status_code == 200
        assert sw_real.json()["mode"] == "real"
        assert (await client.get("/_mock/state")).status_code == 404
        assert real_cfg.session_path.is_file()
        assert "real-tok-keep" in real_cfg.session_path.read_text(encoding="utf-8")

        # Shutdown API triggers callback cleanly
        shut_resp = await client.post("/api/runtime/shutdown")
        assert shut_resp.status_code == 200
        assert shut_resp.json()["ok"] is True
        await asyncio.sleep(0.32)
        assert shutdown_called is True

    # 4. LAN security: loopback sees LAN PIN; remote LAN client NEVER sees PIN & gets 403 on ops
    lan_cfg = AppConfig(
        data_dir=tmp_data_dir / "lan-ctrl",
        mock=True,
        lan=True,
        host="0.0.0.0",
    )
    lan_app = create_app(
        lan_cfg,
        lan_pin="246810",
        rate_limiter=_RecordingRateLimiter(),
        lan_url="http://192.168.1.20:8765",
        shutdown_callback=lambda: None,
    )
    async with lan_app.router.lifespan_context(lan_app):
        # Loopback sees PIN and controls
        async with _make_client(lan_app) as local_client:
            local_info = (await local_client.get("/api/runtime/info")).json()
            assert local_info["lan_pin"] == "246810"
            assert local_info["lan_url"] == "http://192.168.1.20:8765"
            assert local_info["can_switch_mode"] is True
            assert local_info["can_shutdown"] is True

        # Remote LAN client authenticates with PIN, still NEVER gets lan_pin and cannot switch/stop
        remote_transport = httpx.ASGITransport(
            app=lan_app,
            client=("192.168.1.99", 51234),
        )
        async with httpx.AsyncClient(
            transport=remote_transport,
            base_url="http://192.168.1.20:8765",
        ) as remote_client:
            auth_resp = await remote_client.post("/api/lan-auth", json={"pin": "246810"})
            assert auth_resp.status_code == 200
            remote_info = (await remote_client.get("/api/runtime/info")).json()
            assert remote_info["lan_pin"] is None
            assert remote_info["can_switch_mode"] is False
            assert remote_info["can_shutdown"] is False

            assert (
                await remote_client.post("/api/runtime/mode", json={"mock": False})
            ).status_code == 403
            assert (
                await remote_client.post("/api/runtime/keep-awake", json={"enabled": True})
            ).status_code == 403
            assert (await remote_client.post("/api/runtime/shutdown")).status_code == 403
