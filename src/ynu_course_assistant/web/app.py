from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import sys
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from fastapi import Body, FastAPI, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from ynu_course_assistant.config import AppConfig
from ynu_course_assistant.engine import (
    AppEvent,
    BatchNotFoundError,
    ChallengeInvalidError,
    CourseMonitor,
    EventBus,
    MonitorSnapshot,
    MonitorStartError,
    MonitorState,
    PreflightReport,
    RateLimiter,
    SafetyTelemetry,
    SessionManager,
    SessionNotActiveError,
    SessionSnapshot,
    TooManySubscribersError,
    run_preflight,
)
from ynu_course_assistant.keep_awake import KeepAwakeManager, KeepAwakeStatus
from ynu_course_assistant.mock_server import (
    MockYnuState,
    create_mock_admin_router,
    create_mock_ynu_app,
)
from ynu_course_assistant.protocol import (
    AuthExpiredSignal,
    BatchInfo,
    CourseSearchPage,
    CourseType,
    RateLimitSignal,
    SelectedCourse,
    TimetableSnapshot,
    UpstreamHttpError,
    YnuApiClient,
    YnuProtocolError,
)
from ynu_course_assistant.storage import (
    AuditLogRecord,
    SessionStore,
    StateDB,
    WatchItemRecord,
    WatchStatus,
)
from ynu_course_assistant.web.security import LanAuthGuard, SecurityMiddleware

logger = logging.getLogger(__name__)

_PREF_POLL_MIN = "poll_interval_min_sec"
_PREF_POLL_MAX = "poll_interval_max_sec"
MAX_ACTIVE_WATCH_ITEMS: int = 12
_DEFAULT_SEARCH_CACHE_TTL_SEC: float = 8.0
_MAX_SEARCH_CACHE_ENTRIES: int = 32
def resolve_static_dir() -> Path:
    """Resolve static web UI directory for both source runs and PyInstaller frozen bundles."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(str(meipass)) / "ynu_course_assistant" / "web" / "static"
        if bundled.is_dir():
            return bundled
    return Path(__file__).resolve().parent / "static"


_STATIC_DIR = resolve_static_dir()
_SENSITIVE_FIELD_SUBSTRINGS: tuple[str, ...] = (
    "password",
    "passwd",
    "pwd",
    "pin",
    "token",
    "_weu",
    "jsessionid",
)
_PLACEHOLDER_INDEX_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>云南大学本科生选课助手</title>
</head>
<body>
  <main>
    <h1>云南大学本科生选课助手</h1>
    <p>后端服务已就绪。</p>
  </main>
</body>
</html>
"""


class LanAuthStatusResponse(BaseModel):
    lan_enabled: bool
    lan_readonly: bool
    is_loopback: bool
    authenticated: bool


class LanAuthRequest(BaseModel):
    pin: str = Field(min_length=1, repr=False)


class LanAuthResponse(BaseModel):
    authenticated: bool
    lan_enabled: bool
    lan_readonly: bool


class CaptchaResponse(BaseModel):
    challenge_id: str
    image_data_url: str


class LoginRequest(BaseModel):
    challenge_id: str = Field(min_length=1)
    student_code: str = Field(min_length=1)
    password: str = Field(min_length=1, repr=False)
    verify_code: str = Field(min_length=1)


class BatchesResponse(BaseModel):
    batch_code: str
    batch_name: str
    available_batches: list[BatchInfo]


class SelectBatchRequest(BaseModel):
    batch_code: str = Field(min_length=1)


class SelectedCoursesResponse(BaseModel):
    items: list[SelectedCourse]
    total_credits: float


class WatchListResponse(BaseModel):
    items: list[WatchItemRecord]


class WatchCreateRequest(BaseModel):
    teaching_class_id: str = Field(min_length=1)
    course_number: str = ""
    course_name: str = Field(min_length=1)
    teacher_name: str = ""
    course_type_code: str = Field(min_length=1)
    teaching_place: str = ""
    credit: str = ""
    conflict_group_id: str | None = None
    batch_code: str | None = None


class WatchDeleteResponse(BaseModel):
    ok: bool
    id: int


class WatchUpdateRequest(BaseModel):
    conflict_group_id: str | None = None


class WatchReorderRequest(BaseModel):
    item_ids: list[int] = Field(min_length=1, max_length=200)


class WatchCleanupResponse(BaseModel):
    removed_count: int


class HealthResponse(BaseModel):
    ok: bool
    uptime_sec: float
    mode: str
    active_watch_count: int
    max_active_watch_items: int
    sse_subscribers: int
    max_sse_subscribers: int
    safety: SafetyTelemetry


class _SseSafeGZipMiddleware:
    """Apply GZip compression to JSON & static assets while bypassing SSE streams."""

    def __init__(self, app: ASGIApp, minimum_size: int = 1024) -> None:
        self._raw_app = app
        self._gzip_app = GZipMiddleware(app, minimum_size=minimum_size)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = str(scope.get("path", "")).rstrip("/") or "/"
            if path == "/api/events":
                await self._raw_app(scope, receive, send)
                return
        await self._gzip_app(scope, receive, send)


class StartMonitorRequest(BaseModel):
    scheduled_start_at: datetime | None = None
    auto_wait_batch_open: bool = True
    ignore_window_wait: bool = False


class PauseMonitorRequest(BaseModel):
    reason: str = "手动暂停"


class SettingsResponse(BaseModel):
    poll_interval_min_sec: float
    poll_interval_max_sec: float
    min_request_gap_sec: float
    heartbeat_interval_sec: float
    max_requests_per_minute: int = 20
    max_active_watch_items: int = MAX_ACTIVE_WATCH_ITEMS


class SettingsUpdateRequest(BaseModel):
    poll_interval_min_sec: float | None = None
    poll_interval_max_sec: float | None = None


class LogsResponse(BaseModel):
    items: list[AuditLogRecord]


class RuntimeInfoResponse(BaseModel):
    mode: Literal["real", "mock"]
    local_url: str
    lan_enabled: bool
    lan_readonly: bool
    lan_url: str | None
    lan_pin: str | None
    is_loopback: bool
    keep_awake: KeepAwakeStatus
    can_switch_mode: bool
    can_shutdown: bool


class RuntimeModeRequest(BaseModel):
    mock: bool


class KeepAwakeToggleRequest(BaseModel):
    enabled: bool


class ShutdownResponse(BaseModel):
    ok: bool
    message: str


@dataclass
class AppRuntime:
    """Live runtime dependencies attached to `app.state.runtime`."""

    config: AppConfig
    db: StateDB
    session_store: SessionStore
    client: YnuApiClient
    rate_limiter: RateLimiter
    event_bus: EventBus
    session_manager: SessionManager
    monitor: CourseMonitor
    security: LanAuthGuard
    mock_state: MockYnuState | None
    keep_awake: KeepAwakeManager
    local_url: str
    lan_url: str | None = None
    shutdown_callback: Callable[[], None] | None = None


def _is_sensitive_name(name: str) -> bool:
    lowered = name.lower()
    return any(sub in lowered for sub in _SENSITIVE_FIELD_SUBSTRINGS)


def _redact_obj(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(k): "[REDACTED]" if _is_sensitive_name(str(k)) else _redact_obj(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_obj(item) for item in value]
    return value


_SENSITIVE_VALIDATION_PATHS: frozenset[str] = frozenset(
    {"/api/auth/login", "/api/lan-auth"}
)


def _sanitize_validation_errors(
    errors: Sequence[Any],
    *,
    sensitive_path: bool = False,
) -> list[Any]:
    sanitized: list[Any] = []
    for err in errors:
        if isinstance(err, dict):
            entry = dict(err)
            # Never echo raw user input (dict, list, or bare string) back in 422 responses.
            entry.pop("input", None)
            if "ctx" in entry:
                entry["ctx"] = "[REDACTED]" if sensitive_path else _redact_obj(entry["ctx"])
            sanitized.append(entry)
        else:
            sanitized.append("[REDACTED]" if sensitive_path else _redact_obj(err))
    return sanitized


def _restore_poll_interval_prefs(db: StateDB, rate_limiter: RateLimiter) -> None:
    raw_min = db.get_pref(_PREF_POLL_MIN)
    raw_max = db.get_pref(_PREF_POLL_MAX)
    if raw_min is None and raw_max is None:
        return
    try:
        min_val = (
            float(raw_min) if raw_min is not None else rate_limiter.poll_interval_min_sec
        )
        max_val = (
            float(raw_max) if raw_max is not None else rate_limiter.poll_interval_max_sec
        )
        rate_limiter.update_intervals(min_val, max_val)
    except (TypeError, ValueError):
        logger.warning(
            "Ignoring invalid persisted poll interval preferences (min=%r, max=%r)",
            raw_min,
            raw_max,
        )


def _sum_credits(courses: Sequence[SelectedCourse]) -> float:
    total = 0.0
    for course in courses:
        raw = course.credit.strip()
        if not raw:
            continue
        try:
            value = float(raw)
        except ValueError:
            continue
        if math.isfinite(value) and value >= 0.0:
            total += value
    return round(total, 2)


def _format_sse_event(event_type: str, payload: dict[str, Any]) -> str:
    safe_type = event_type.replace("\r", "").replace("\n", "").strip() or "message"
    serialized = json.dumps(payload, ensure_ascii=False)
    return f"event: {safe_type}\ndata: {serialized}\n\n"


def create_app(
    config: AppConfig,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    lan_pin: str | None = None,
    rate_limiter: RateLimiter | None = None,
    monitor_verify_interval_sec: float = 1.5,
    security_clock: Callable[[], float] = time.monotonic,
    sse_keepalive_sec: float = 15.0,
    search_cache_ttl_sec: float = _DEFAULT_SEARCH_CACHE_TTL_SEC,
    keep_awake_manager: KeepAwakeManager | None = None,
    enable_keep_awake: bool = False,
    local_url: str | None = None,
    lan_url: str | None = None,
    shutdown_callback: Callable[[], None] | None = None,
) -> FastAPI:
    """Create the configured FastAPI application with security guards and runtime state."""
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    started_at_monotonic = time.monotonic()

    db = StateDB(config.db_path)
    db.init_schema()
    real_session_store = SessionStore(config.session_path)
    mock_session_store = SessionStore(config.data_dir / "mock_session.json")
    active_session_store = mock_session_store if config.mock else real_session_store

    mock_state: MockYnuState | None = None
    real_transport = transport if not config.mock else None
    effective_transport = transport
    if config.mock and effective_transport is None:
        mock_app, mock_state = create_mock_ynu_app()
        effective_transport = httpx.ASGITransport(app=mock_app)

    client = YnuApiClient.from_config(config, transport=effective_transport)
    effective_rate_limiter = (
        rate_limiter
        if rate_limiter is not None
        else RateLimiter(
            poll_interval_min_sec=config.poll_interval_min_sec,
            poll_interval_max_sec=config.poll_interval_max_sec,
            min_request_gap_sec=config.min_request_gap_sec,
        )
    )
    client.register_latency_observer(effective_rate_limiter.observe_latency)
    _restore_poll_interval_prefs(db, effective_rate_limiter)

    search_cache: OrderedDict[
        tuple[int, str, str, str, int, int],
        tuple[float, CourseSearchPage],
    ] = OrderedDict()

    event_bus = EventBus()
    session_manager = SessionManager(
        config=config,
        client=client,
        session_store=active_session_store,
        db=db,
        event_bus=event_bus,
        rate_limiter=effective_rate_limiter,
    )
    monitor = CourseMonitor(
        config=config,
        db=db,
        client=client,
        session_manager=session_manager,
        rate_limiter=effective_rate_limiter,
        event_bus=event_bus,
        verify_interval_sec=monitor_verify_interval_sec,
    )

    def _should_skip_heartbeat() -> bool:
        mon_snap = monitor.snapshot()
        return (
            mon_snap.state in {MonitorState.PAUSED_RATE_LIMITED, MonitorState.WAITING_UPSTREAM}
            or mon_snap.backoff_until is not None
            or effective_rate_limiter.consecutive_rate_limits > 0
        )

    session_manager.register_heartbeat_guard(_should_skip_heartbeat)
    security = LanAuthGuard(config, pin=lan_pin, clock=security_clock)
    keep_awake = keep_awake_manager if keep_awake_manager is not None else KeepAwakeManager()
    resolved_local_url = local_url or f"http://127.0.0.1:{config.port}"
    mode_switch_lock = asyncio.Lock()

    runtime = AppRuntime(
        config=config,
        db=db,
        session_store=active_session_store,
        client=client,
        rate_limiter=effective_rate_limiter,
        event_bus=event_bus,
        session_manager=session_manager,
        monitor=monitor,
        security=security,
        mock_state=mock_state,
        keep_awake=keep_awake,
        local_url=resolved_local_url,
        lan_url=lan_url if (config.lan or config.lan_readonly) else None,
        shutdown_callback=shutdown_callback,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        db.init_schema()
        if enable_keep_awake:
            keep_awake.start()
        try:
            db.prune_logs()
        except Exception:
            logger.warning("Failed to prune audit logs during startup", exc_info=True)
        _restore_poll_interval_prefs(db, effective_rate_limiter)
        try:
            await session_manager.restore_from_disk()
        except Exception:
            logger.warning("Failed to restore session from disk during startup", exc_info=True)
        session_manager.start_heartbeat()
        try:
            yield
        finally:
            try:
                keep_awake.stop()
            except Exception:
                logger.exception("Error stopping keep-awake manager")
            try:
                await monitor.shutdown()
            except Exception:
                logger.exception("Error shutting down monitor")
            try:
                await session_manager.stop_heartbeat()
            except Exception:
                logger.exception("Error stopping session heartbeat")
            try:
                event_bus.close()
            except Exception:
                logger.exception("Error closing event bus")
            try:
                await client.aclose()
            except Exception:
                logger.exception("Error closing upstream HTTP client")
            try:
                db.close()
            except Exception:
                logger.exception("Error closing StateDB")

    app = FastAPI(
        title="YNU Course Assistant",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.runtime = runtime
    app.add_middleware(_SseSafeGZipMiddleware, minimum_size=1024)
    app.add_middleware(SecurityMiddleware, guard=security)

    @app.exception_handler(RequestValidationError)
    async def _validation_exception_handler(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        normalized_path = request.url.path.rstrip("/") or "/"
        sensitive_path = normalized_path in _SENSITIVE_VALIDATION_PATHS
        safe_errors = _sanitize_validation_errors(
            exc.errors(),
            sensitive_path=sensitive_path,
        )
        return JSONResponse(
            status_code=422,
            content={"detail": jsonable_encoder(safe_errors)},
        )

    def _current_settings() -> SettingsResponse:
        return SettingsResponse(
            poll_interval_min_sec=effective_rate_limiter.poll_interval_min_sec,
            poll_interval_max_sec=effective_rate_limiter.poll_interval_max_sec,
            min_request_gap_sec=effective_rate_limiter.min_request_gap_sec,
            heartbeat_interval_sec=config.heartbeat_interval_sec,
            max_requests_per_minute=effective_rate_limiter.max_requests_per_minute,
            max_active_watch_items=MAX_ACTIVE_WATCH_ITEMS,
        )

    def _require_active_session_and_batch() -> tuple[Any, SessionSnapshot]:
        try:
            creds = session_manager.get_auth_context()
        except SessionNotActiveError as exc:
            raise HTTPException(status_code=401, detail="请先完成登录") from exc
        snap = session_manager.snapshot()
        if not snap.batch_code:
            raise HTTPException(status_code=400, detail="当前未选择有效的选课轮次")
        return creds, snap

    def _build_runtime_info(request: Request) -> RuntimeInfoResponse:
        is_loopback = security.is_trusted_loopback_request(request)
        lan_enabled = security.lan_enabled
        return RuntimeInfoResponse(
            mode="mock" if runtime.config.mock else "real",
            local_url=runtime.local_url,
            lan_enabled=lan_enabled,
            lan_readonly=security.lan_readonly,
            lan_url=runtime.lan_url if lan_enabled else None,
            lan_pin=security.pin if (is_loopback and lan_enabled) else None,
            is_loopback=is_loopback,
            keep_awake=keep_awake.status(),
            can_switch_mode=is_loopback,
            can_shutdown=is_loopback and runtime.shutdown_callback is not None,
        )

    def _require_loopback_control(request: Request, action: str) -> None:
        if not security.is_trusted_loopback_request(request):
            raise HTTPException(
                status_code=403,
                detail=f"为保护安全，仅允许在本机（127.0.0.1）执行「{action}」操作",
            )

    @app.get("/api/health", response_model=HealthResponse)
    async def api_health() -> HealthResponse:
        mon_snap = monitor.snapshot()
        return HealthResponse(
            ok=True,
            uptime_sec=round(max(0.0, time.monotonic() - started_at_monotonic), 1),
            mode="mock" if runtime.config.mock else "real",
            active_watch_count=mon_snap.active_watch_count,
            max_active_watch_items=MAX_ACTIVE_WATCH_ITEMS,
            sse_subscribers=event_bus.subscriber_count,
            max_sse_subscribers=event_bus.max_subscribers,
            safety=effective_rate_limiter.telemetry(
                paused=mon_snap.state == MonitorState.PAUSED_RATE_LIMITED,
                recovering=mon_snap.state == MonitorState.WAITING_UPSTREAM,
            ),
        )

    @app.get("/api/runtime/info", response_model=RuntimeInfoResponse)
    async def api_runtime_info(request: Request) -> RuntimeInfoResponse:
        return _build_runtime_info(request)

    @app.post("/api/runtime/mode", response_model=RuntimeInfoResponse)
    async def api_runtime_mode(
        request: Request,
        body: RuntimeModeRequest,
    ) -> RuntimeInfoResponse:
        _require_loopback_control(request, "切换运行模式")
        async with mode_switch_lock:
            if body.mock != runtime.config.mock:
                await monitor.pause("切换运行模式")
                search_cache.clear()
                effective_rate_limiter.reset_breaker()

                if body.mock:
                    new_mock_app, new_mock_state = create_mock_ynu_app()
                    await client.replace_transport(httpx.ASGITransport(app=new_mock_app))
                    runtime.mock_state = new_mock_state
                    runtime.config = runtime.config.model_copy(update={"mock": True})
                    runtime.session_store = mock_session_store
                    await session_manager.reset_for_mode_switch(mock_session_store)
                    db.append_log(
                        level="INFO",
                        event_type="runtime_mode_switched",
                        message="已切换至本地离线模拟演练模式（不会请求真实教务系统）",
                        details={"mode": "mock"},
                    )
                else:
                    await client.replace_transport(real_transport)
                    runtime.mock_state = None
                    runtime.config = runtime.config.model_copy(update={"mock": False})
                    runtime.session_store = real_session_store
                    await session_manager.reset_for_mode_switch(real_session_store)
                    db.append_log(
                        level="INFO",
                        event_type="runtime_mode_switched",
                        message="已切换至真实教务选课模式",
                        details={"mode": "real"},
                    )
                event_bus.publish_event(
                    "runtime_updated",
                    {"mode": "mock" if runtime.config.mock else "real"},
                )
        return _build_runtime_info(request)

    @app.post("/api/runtime/keep-awake", response_model=KeepAwakeStatus)
    async def api_runtime_keep_awake(
        request: Request,
        body: KeepAwakeToggleRequest,
    ) -> KeepAwakeStatus:
        _require_loopback_control(request, "切换防休眠设置")
        status = keep_awake.start() if body.enabled else keep_awake.stop()
        event_bus.publish_event("keep_awake_updated", status.model_dump(mode="json"))
        return status

    @app.post("/api/runtime/shutdown", response_model=ShutdownResponse)
    async def api_runtime_shutdown(request: Request) -> ShutdownResponse:
        _require_loopback_control(request, "关闭本地选课助手")
        if runtime.shutdown_callback is None:
            raise HTTPException(
                status_code=400,
                detail="当前运行方式未托管进程生命周期，请直接关闭启动窗口",
            )
        await monitor.pause("用户通过网页安全关闭助手")
        keep_awake.stop()
        event_bus.publish_event(
            "server_shutdown",
            {"message": "选课助手正在安全关闭，可关闭此浏览器标签页"},
        )
        cb = runtime.shutdown_callback
        loop = asyncio.get_running_loop()
        loop.call_later(0.25, cb)
        return ShutdownResponse(
            ok=True,
            message="选课助手已安全停止监控与防休眠，正在退出本地服务",
        )

    @app.get("/api/preflight", response_model=PreflightReport)
    async def api_preflight() -> PreflightReport:
        await effective_rate_limiter.acquire("interactive")
        return await run_preflight(runtime.config, client)

    @app.get("/api/lan-auth/status", response_model=LanAuthStatusResponse)
    async def api_lan_auth_status(request: Request) -> LanAuthStatusResponse:
        is_loopback = security.is_trusted_loopback_request(request)
        authenticated = security.is_authenticated_request(request)
        return LanAuthStatusResponse(
            lan_enabled=security.lan_enabled,
            lan_readonly=security.lan_readonly,
            is_loopback=is_loopback,
            authenticated=authenticated,
        )

    @app.post("/api/lan-auth")
    async def api_lan_auth(request: Request, body: LanAuthRequest) -> JSONResponse:
        if not security.lan_enabled:
            raise HTTPException(status_code=400, detail="当前未启用局域网 PIN 认证模式")

        client_ip = security.extract_client_ip(request)
        ok, retry_after = security.verify_pin(client_ip, body.pin)
        if retry_after is not None:
            return JSONResponse(
                status_code=429,
                content={"detail": f"PIN 验证失败次数过多，请 {retry_after} 秒后再试"},
                headers={"Retry-After": str(retry_after)},
            )
        if not ok:
            return JSONResponse(
                status_code=401,
                content={"detail": "PIN 错误，请重试"},
            )

        cookie_value = security.issue_session_cookie()
        payload = LanAuthResponse(
            authenticated=True,
            lan_enabled=security.lan_enabled,
            lan_readonly=security.lan_readonly,
        )
        response = JSONResponse(status_code=200, content=payload.model_dump(mode="json"))
        response.set_cookie(
            key=security.cookie_name,
            value=cookie_value,
            httponly=True,
            samesite="strict",
            path="/",
            secure=False,
        )
        return response

    @app.post("/api/auth/captcha", response_model=CaptchaResponse)
    async def api_auth_captcha() -> CaptchaResponse:
        await effective_rate_limiter.acquire("interactive")
        try:
            challenge_id, image_data_url = await session_manager.start_captcha()
        except RateLimitSignal as exc:
            effective_rate_limiter.record_rate_limit(retry_after_sec=exc.retry_after_sec)
            raise HTTPException(status_code=429, detail=exc.detail) from exc
        except (UpstreamHttpError, YnuProtocolError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        effective_rate_limiter.record_success()
        return CaptchaResponse(challenge_id=challenge_id, image_data_url=image_data_url)

    @app.post("/api/auth/login", response_model=SessionSnapshot)
    async def api_auth_login(body: LoginRequest) -> SessionSnapshot:
        prior_student = session_manager.snapshot().student_code.strip()
        next_student = body.student_code.strip()
        switching_account = bool(
            prior_student and next_student and prior_student != next_student
        )
        if switching_account:
            await monitor.pause("切换账号，已自动暂停监控")

        await effective_rate_limiter.acquire("interactive")
        try:
            snap = await session_manager.submit_login(
                challenge_id=body.challenge_id,
                student_code=body.student_code,
                password=body.password,
                verify_code=body.verify_code,
            )
        except ChallengeInvalidError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except AuthExpiredSignal as exc:
            raise HTTPException(status_code=401, detail=exc.detail) from exc
        except RateLimitSignal as exc:
            effective_rate_limiter.record_rate_limit(retry_after_sec=exc.retry_after_sec)
            raise HTTPException(status_code=429, detail=exc.detail) from exc
        except UpstreamHttpError as exc:
            raise HTTPException(status_code=502, detail=exc.detail) from exc
        except YnuProtocolError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        effective_rate_limiter.record_success()
        if switching_account:
            db.append_log(
                level="WARN",
                event_type="account_switch",
                message="检测到切换账号登录，已自动暂停监控，请核对待抢清单后再手动启动",
                details={
                    "previous_student_code": prior_student,
                    "new_student_code": snap.student_code,
                },
            )
        return snap

    @app.post("/api/auth/logout", response_model=SessionSnapshot)
    async def api_auth_logout() -> SessionSnapshot:
        await monitor.pause("退出登录")
        return await session_manager.logout()

    @app.get("/api/auth/status", response_model=SessionSnapshot)
    async def api_auth_status() -> SessionSnapshot:
        return session_manager.snapshot()

    @app.post("/api/auth/retry-restore", response_model=SessionSnapshot)
    async def api_auth_retry_restore() -> SessionSnapshot:
        await effective_rate_limiter.acquire("interactive")
        return await session_manager.restore_from_disk()

    @app.get("/api/batches", response_model=BatchesResponse)
    async def api_batches(refresh: bool = Query(default=False)) -> BatchesResponse:
        if not refresh:
            snap = session_manager.snapshot()
            return BatchesResponse(
                batch_code=snap.batch_code,
                batch_name=snap.batch_name,
                available_batches=snap.available_batches,
            )

        try:
            session_manager.get_auth_context()
        except SessionNotActiveError as exc:
            raise HTTPException(status_code=401, detail="请先完成登录") from exc

        await effective_rate_limiter.acquire("interactive")
        try:
            creds = session_manager.get_auth_context()
        except SessionNotActiveError as exc:
            raise HTTPException(status_code=401, detail="请先完成登录") from exc
        try:
            batches = await client.list_batches(creds)
        except AuthExpiredSignal as exc:
            await session_manager.handle_possible_expiry(exc.generation)
            raise HTTPException(status_code=401, detail="登录状态已失效，请重新登录") from exc
        except RateLimitSignal as exc:
            effective_rate_limiter.record_rate_limit(retry_after_sec=exc.retry_after_sec)
            raise HTTPException(status_code=429, detail=exc.detail) from exc
        except (UpstreamHttpError, YnuProtocolError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        await session_manager.update_available_batches(batches, generation=creds.generation)
        effective_rate_limiter.record_success()
        snap = session_manager.snapshot()
        return BatchesResponse(
            batch_code=snap.batch_code,
            batch_name=snap.batch_name,
            available_batches=batches,
        )

    @app.post("/api/batches/select", response_model=SessionSnapshot)
    async def api_batches_select(body: SelectBatchRequest) -> SessionSnapshot:
        try:
            session_manager.get_auth_context()
        except SessionNotActiveError as exc:
            raise HTTPException(status_code=401, detail="请先完成登录") from exc

        await effective_rate_limiter.acquire("interactive")
        try:
            snap = await session_manager.select_batch(body.batch_code)
        except SessionNotActiveError as exc:
            raise HTTPException(status_code=401, detail="请先完成登录") from exc
        except AuthExpiredSignal as exc:
            raise HTTPException(status_code=401, detail="登录状态已失效，请重新登录") from exc
        except BatchNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RateLimitSignal as exc:
            effective_rate_limiter.record_rate_limit(retry_after_sec=exc.retry_after_sec)
            raise HTTPException(status_code=429, detail=exc.detail) from exc
        except (UpstreamHttpError, YnuProtocolError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        effective_rate_limiter.record_success()
        return snap

    @app.get("/api/courses/search", response_model=CourseSearchPage)
    async def api_courses_search(
        course_type: str = Query(default="public"),
        keyword: str = Query(default=""),
        page: int = Query(default=0, ge=0),
        page_size: int = Query(default=50, ge=1, le=200),
        force_refresh: bool = Query(default=False),
    ) -> CourseSearchPage:
        try:
            resolved_type = CourseType.from_any(course_type)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        creds_pre, snap_pre = _require_active_session_and_batch()
        cache_key = (
            creds_pre.generation,
            snap_pre.batch_code,
            resolved_type.code,
            keyword.strip(),
            page,
            page_size,
        )
        now_mono = time.monotonic()
        if not force_refresh and search_cache_ttl_sec > 0.0:
            cached = search_cache.get(cache_key)
            if cached is not None:
                cached_at, cached_page = cached
                if now_mono - cached_at <= search_cache_ttl_sec:
                    search_cache.move_to_end(cache_key)
                    return cached_page
                search_cache.pop(cache_key, None)

        await effective_rate_limiter.acquire("interactive")
        creds, snap = _require_active_session_and_batch()
        try:
            result = await client.query_courses(
                creds,
                student_code=snap.student_code,
                campus=snap.campus,
                batch_code=snap.batch_code,
                course_type=resolved_type,
                query_content=keyword,
                page_number=page,
                page_size=page_size,
            )
        except AuthExpiredSignal as exc:
            await session_manager.handle_possible_expiry(exc.generation)
            raise HTTPException(status_code=401, detail="登录状态已失效，请重新登录") from exc
        except RateLimitSignal as exc:
            effective_rate_limiter.record_rate_limit(retry_after_sec=exc.retry_after_sec)
            raise HTTPException(status_code=429, detail=exc.detail) from exc
        except (UpstreamHttpError, YnuProtocolError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        session_manager.mark_activity()
        effective_rate_limiter.record_success()
        if search_cache_ttl_sec > 0.0:
            live_key = (
                creds.generation,
                snap.batch_code,
                resolved_type.code,
                keyword.strip(),
                page,
                page_size,
            )
            search_cache[live_key] = (time.monotonic(), result)
            search_cache.move_to_end(live_key)
            while len(search_cache) > _MAX_SEARCH_CACHE_ENTRIES:
                search_cache.popitem(last=False)
        return result

    @app.get("/api/courses/selected", response_model=SelectedCoursesResponse)
    async def api_courses_selected() -> SelectedCoursesResponse:
        _require_active_session_and_batch()
        await effective_rate_limiter.acquire("interactive")
        creds, snap = _require_active_session_and_batch()
        try:
            items = await client.list_selected_courses(
                creds,
                student_code=snap.student_code,
                batch_code=snap.batch_code,
            )
        except AuthExpiredSignal as exc:
            await session_manager.handle_possible_expiry(exc.generation)
            raise HTTPException(status_code=401, detail="登录状态已失效，请重新登录") from exc
        except RateLimitSignal as exc:
            effective_rate_limiter.record_rate_limit(retry_after_sec=exc.retry_after_sec)
            raise HTTPException(status_code=429, detail=exc.detail) from exc
        except (UpstreamHttpError, YnuProtocolError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        session_manager.mark_activity()
        effective_rate_limiter.record_success()
        return SelectedCoursesResponse(items=items, total_credits=_sum_credits(items))

    @app.get("/api/courses/timetable", response_model=TimetableSnapshot)
    async def api_courses_timetable() -> TimetableSnapshot:
        _require_active_session_and_batch()

        async def _pace_between_timetable_calls() -> None:
            await effective_rate_limiter.acquire("interactive")

        await effective_rate_limiter.acquire("interactive")
        creds, snap = _require_active_session_and_batch()
        try:
            timetable = await client.get_timetable(
                creds,
                student_code=snap.student_code,
                batch_code=snap.batch_code,
                between_requests=_pace_between_timetable_calls,
            )
        except AuthExpiredSignal as exc:
            await session_manager.handle_possible_expiry(exc.generation)
            raise HTTPException(status_code=401, detail="登录状态已失效，请重新登录") from exc
        except RateLimitSignal as exc:
            effective_rate_limiter.record_rate_limit(retry_after_sec=exc.retry_after_sec)
            raise HTTPException(status_code=429, detail=exc.detail) from exc
        except (UpstreamHttpError, YnuProtocolError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        session_manager.mark_activity()
        effective_rate_limiter.record_success()
        return timetable

    @app.get("/api/watch", response_model=WatchListResponse)
    async def api_watch_list(include_removed: bool = Query(default=False)) -> WatchListResponse:
        return WatchListResponse(items=db.list_watch_items(include_removed=include_removed))

    @app.post("/api/watch", response_model=WatchItemRecord, status_code=201)
    async def api_watch_create(body: WatchCreateRequest) -> WatchItemRecord:
        teaching_class_id = body.teaching_class_id.strip()
        course_name = body.course_name.strip()
        if not teaching_class_id or not course_name:
            raise HTTPException(status_code=400, detail="教学班编号与课程名称不能为空")

        try:
            normalized_type = CourseType.from_any(body.course_type_code).code
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        resolved_batch = (body.batch_code or "").strip() or session_manager.snapshot().batch_code
        if not resolved_batch:
            raise HTTPException(
                status_code=400,
                detail="未指定选课轮次且当前无活动登录轮次，请先登录或提供 batch_code",
            )

        existing = db.get_watch_item_by_key(resolved_batch, teaching_class_id)
        if existing is not None:
            if existing.status == WatchStatus.CONFIRMED:
                raise HTTPException(
                    status_code=409,
                    detail="该教学班已抢到并保留，无需重复添加",
                )
            if existing.status in (WatchStatus.BLOCKED, WatchStatus.RETIRED_BY_CONFLICT):
                raise HTTPException(
                    status_code=409,
                    detail="该教学班当前处于已屏蔽/同组已停状态，请使用「恢复监控 / 重试」重新启用",
                )
            if existing.status == WatchStatus.STALE_BATCH:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "该教学班当前处于旧批次状态，请使用「恢复监控 / 重试」"
                        "或移除后再重新添加"
                    ),
                )

        is_new_active_watch = existing is None or existing.status == WatchStatus.REMOVED
        if (
            is_new_active_watch
            and db.count_active_watching(resolved_batch) >= MAX_ACTIVE_WATCH_ITEMS
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"为防止高频请求触发封号或压垮教务系统，同时监控课程上限为 "
                    f"{MAX_ACTIVE_WATCH_ITEMS} 门，请先移除不需要的课程"
                ),
            )

        conflict_group_id = (body.conflict_group_id or "").strip() or None
        record = db.upsert_watch_item(
            batch_code=resolved_batch,
            teaching_class_id=teaching_class_id,
            course_number=body.course_number.strip(),
            course_name=course_name,
            teacher_name=body.teacher_name.strip(),
            course_type_code=normalized_type,
            teaching_place=body.teaching_place.strip(),
            credit=body.credit.strip(),
            conflict_group_id=conflict_group_id,
            status=WatchStatus.WATCHING,
        )
        db.append_log(
            level="INFO",
            event_type="watch_added",
            message=f"已添加监控课程：{record.course_name}",
            teaching_class_id=record.teaching_class_id,
            details={
                "id": record.id,
                "batch_code": record.batch_code,
                "course_type_code": record.course_type_code,
                "conflict_group_id": record.conflict_group_id,
            },
        )
        event_bus.publish_event("watch_updated", record.model_dump(mode="json"))
        event_bus.publish_event("monitor_updated", monitor.snapshot().model_dump(mode="json"))
        return record

    @app.delete("/api/watch/{item_id}", response_model=WatchDeleteResponse)
    async def api_watch_delete(item_id: int) -> WatchDeleteResponse:
        existing = db.get_watch_item(item_id)
        if existing is None or existing.status == WatchStatus.REMOVED:
            raise HTTPException(status_code=404, detail="监控项不存在")

        db.update_watch_status(item_id, WatchStatus.REMOVED, message="已移除监控")
        updated = db.get_watch_item(item_id)
        db.append_log(
            level="INFO",
            event_type="watch_removed",
            message=f"已移除监控课程：{existing.course_name}",
            teaching_class_id=existing.teaching_class_id,
            details={"id": item_id},
        )
        if updated is not None:
            event_bus.publish_event("watch_updated", updated.model_dump(mode="json"))
        event_bus.publish_event("monitor_updated", monitor.snapshot().model_dump(mode="json"))
        return WatchDeleteResponse(ok=True, id=item_id)

    @app.patch("/api/watch/{item_id}", response_model=WatchItemRecord)
    async def api_watch_update(item_id: int, body: WatchUpdateRequest) -> WatchItemRecord:
        existing = db.get_watch_item(item_id)
        if existing is None or existing.status == WatchStatus.REMOVED:
            raise HTTPException(status_code=404, detail="监控项不存在")
        updated = db.update_watch_conflict_group(item_id, body.conflict_group_id)
        assert updated is not None
        db.append_log(
            level="INFO",
            event_type="watch_updated",
            message=(
                f"已更新冲突组：{updated.course_name} -> "
                f"{updated.conflict_group_id or '无冲突组'}"
            ),
            teaching_class_id=updated.teaching_class_id,
            details={"id": updated.id, "conflict_group_id": updated.conflict_group_id},
        )
        event_bus.publish_event("watch_updated", updated.model_dump(mode="json"))
        return updated

    @app.post("/api/watch/reorder", response_model=WatchListResponse)
    async def api_watch_reorder(body: WatchReorderRequest) -> WatchListResponse:
        items = db.reorder_watch_items(body.item_ids)
        event_bus.publish_event(
            "watch_reordered",
            {"items": [item.model_dump(mode="json") for item in items]},
        )
        return WatchListResponse(items=items)

    @app.post("/api/watch/cleanup", response_model=WatchCleanupResponse)
    async def api_watch_cleanup() -> WatchCleanupResponse:
        removed_count = db.clear_inactive_watch_items()
        if removed_count > 0:
            db.append_log(
                level="INFO",
                event_type="watch_cleaned",
                message=f"已一键清理 {removed_count} 条已停/不可选/旧批次记录",
                details={"removed_count": removed_count},
            )
            event_bus.publish_event(
                "watch_reordered",
                {"items": [item.model_dump(mode="json") for item in db.list_watch_items()]},
            )
            event_bus.publish_event("monitor_updated", monitor.snapshot().model_dump(mode="json"))
        return WatchCleanupResponse(removed_count=removed_count)

    @app.post("/api/watch/{item_id}/retry", response_model=WatchItemRecord)
    async def api_watch_retry(item_id: int) -> WatchItemRecord:
        existing = db.get_watch_item(item_id)
        if existing is None or existing.status == WatchStatus.REMOVED:
            raise HTTPException(status_code=404, detail="监控项不存在")

        active_batch = session_manager.snapshot().batch_code
        if not active_batch or existing.batch_code != active_batch:
            raise HTTPException(
                status_code=409,
                detail="该课程所属选课轮次与当前活动轮次不一致，无法恢复监控",
            )
        if (
            existing.status != WatchStatus.WATCHING
            and db.count_active_watching(active_batch) >= MAX_ACTIVE_WATCH_ITEMS
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"同时监控课程已达安全上限（{MAX_ACTIVE_WATCH_ITEMS} 门），"
                    "请先移除部分监控项后再恢复"
                ),
            )

        if existing.status == WatchStatus.CONFIRMED:
            raise HTTPException(status_code=409, detail="该课程已确认选课成功，无需重试")

        if existing.status == WatchStatus.WATCHING:
            return existing

        db.update_watch_status(item_id, WatchStatus.WATCHING, message="已重置为监控中")
        updated = db.get_watch_item(item_id)
        assert updated is not None
        db.append_log(
            level="INFO",
            event_type="watch_retried",
            message=f"已恢复监控课程：{updated.course_name}",
            teaching_class_id=updated.teaching_class_id,
            details={"id": updated.id, "previous_status": existing.status.value},
        )
        event_bus.publish_event("watch_updated", updated.model_dump(mode="json"))
        event_bus.publish_event("monitor_updated", monitor.snapshot().model_dump(mode="json"))
        return updated

    @app.get("/api/monitor/status", response_model=MonitorSnapshot)
    async def api_monitor_status() -> MonitorSnapshot:
        return monitor.snapshot()

    @app.post("/api/monitor/start", response_model=MonitorSnapshot)
    async def api_monitor_start(
        body: Annotated[StartMonitorRequest | None, Body()] = None,
    ) -> MonitorSnapshot:
        try:
            if body is None:
                return await monitor.start()
            return await monitor.start(
                scheduled_start_at=body.scheduled_start_at,
                auto_wait_batch_open=body.auto_wait_batch_open,
                ignore_window_wait=body.ignore_window_wait,
            )
        except MonitorStartError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/monitor/pause", response_model=MonitorSnapshot)
    async def api_monitor_pause(
        body: Annotated[PauseMonitorRequest | None, Body()] = None,
    ) -> MonitorSnapshot:
        reason = body.reason.strip() if body is not None and body.reason.strip() else "手动暂停"
        return await monitor.pause(reason=reason)

    @app.post("/api/monitor/resume", response_model=MonitorSnapshot)
    async def api_monitor_resume() -> MonitorSnapshot:
        try:
            return await monitor.resume()
        except MonitorStartError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/settings", response_model=SettingsResponse)
    async def api_settings_get() -> SettingsResponse:
        return _current_settings()

    @app.patch("/api/settings", response_model=SettingsResponse)
    async def api_settings_patch(body: SettingsUpdateRequest) -> SettingsResponse:
        new_min = (
            body.poll_interval_min_sec
            if body.poll_interval_min_sec is not None
            else effective_rate_limiter.poll_interval_min_sec
        )
        new_max = (
            body.poll_interval_max_sec
            if body.poll_interval_max_sec is not None
            else effective_rate_limiter.poll_interval_max_sec
        )
        try:
            effective_rate_limiter.update_intervals(new_min, new_max)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        db.set_pref(_PREF_POLL_MIN, str(effective_rate_limiter.poll_interval_min_sec))
        db.set_pref(_PREF_POLL_MAX, str(effective_rate_limiter.poll_interval_max_sec))
        db.append_log(
            level="INFO",
            event_type="settings_updated",
            message=(
                f"轮询间隔已更新为 {effective_rate_limiter.poll_interval_min_sec:.1f}s - "
                f"{effective_rate_limiter.poll_interval_max_sec:.1f}s"
            ),
            details={
                "poll_interval_min_sec": effective_rate_limiter.poll_interval_min_sec,
                "poll_interval_max_sec": effective_rate_limiter.poll_interval_max_sec,
            },
        )
        updated = _current_settings()
        event_bus.publish_event("settings_updated", updated.model_dump(mode="json"))
        return updated

    @app.get("/api/logs", response_model=LogsResponse)
    async def api_logs(
        limit: int = Query(default=200, ge=1, le=2000),
        level: str | None = Query(default=None),
    ) -> LogsResponse:
        normalized_level = level.strip().upper() if level is not None and level.strip() else None
        return LogsResponse(items=db.list_logs(limit=limit, level=normalized_level))

    @app.get("/api/events")
    async def api_events(request: Request) -> StreamingResponse:
        try:
            subscription = event_bus.subscribe()
        except TooManySubscribersError as exc:
            raise HTTPException(
                status_code=503,
                detail="实时事件连接数已达上限，请关闭多余标签页后重试",
            ) from exc

        async def _event_stream() -> AsyncIterator[str]:
            async with subscription:
                snapshot_event = AppEvent(
                    type="snapshot",
                    payload={
                        "session": session_manager.snapshot().model_dump(mode="json"),
                        "monitor": monitor.snapshot().model_dump(mode="json"),
                        "watch_items": [
                            item.model_dump(mode="json") for item in db.list_watch_items()
                        ],
                        "settings": _current_settings().model_dump(mode="json"),
                    },
                )
                yield _format_sse_event("snapshot", snapshot_event.model_dump(mode="json"))

                next_task: asyncio.Task[AppEvent] | None = None
                try:
                    while True:
                        if await request.is_disconnected():
                            break
                        if next_task is None:
                            next_task = asyncio.create_task(subscription.__anext__())
                        done, _ = await asyncio.wait(
                            {next_task},
                            timeout=sse_keepalive_sec,
                        )
                        if not done:
                            if await request.is_disconnected():
                                break
                            yield ": keepalive\n\n"
                            continue
                        finished = next_task
                        next_task = None
                        try:
                            event = finished.result()
                        except StopAsyncIteration:
                            break
                        yield _format_sse_event(
                            event.type,
                            event.model_dump(mode="json"),
                        )
                finally:
                    if next_task is not None:
                        if not next_task.done():
                            next_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
                            await next_task

        return StreamingResponse(
            _event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    app.include_router(
        create_mock_admin_router(
            lambda: runtime.mock_state if runtime.config.mock else None
        )
    )

    static_dir = resolve_static_dir()
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=static_dir), name="static")

    @app.get("/", response_model=None)
    @app.get("/index.html", response_model=None)
    async def serve_index() -> Response:
        index_path = static_dir / "index.html"
        if index_path.is_file():
            return FileResponse(index_path)
        return HTMLResponse(content=_PLACEHOLDER_INDEX_HTML, status_code=200)

    @app.get("/favicon.ico", response_model=None)
    async def serve_favicon() -> Response:
        favicon_path = static_dir / "favicon.ico"
        if favicon_path.is_file():
            return FileResponse(favicon_path)
        return Response(status_code=204)

    return app


__all__ = [
    "AppRuntime",
    "BatchesResponse",
    "CaptchaResponse",
    "HealthResponse",
    "KeepAwakeToggleRequest",
    "LanAuthRequest",
    "LanAuthResponse",
    "LanAuthStatusResponse",
    "LoginRequest",
    "LogsResponse",
    "MAX_ACTIVE_WATCH_ITEMS",
    "PauseMonitorRequest",
    "RuntimeInfoResponse",
    "RuntimeModeRequest",
    "SelectBatchRequest",
    "SelectedCoursesResponse",
    "SettingsResponse",
    "SettingsUpdateRequest",
    "ShutdownResponse",
    "WatchCleanupResponse",
    "WatchCreateRequest",
    "WatchDeleteResponse",
    "WatchListResponse",
    "WatchReorderRequest",
    "WatchUpdateRequest",
    "create_app",
    "resolve_static_dir",
]
