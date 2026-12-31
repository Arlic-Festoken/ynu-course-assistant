from __future__ import annotations

import contextlib
import http.cookiejar
import logging
import math
import re
import ssl
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from types import TracebackType
from typing import Any
from urllib.parse import quote, quote_plus
from urllib.request import Request as UrllibRequest

import certifi
import httpx

from ynu_course_assistant.config import AppConfig
from ynu_course_assistant.protocol.endpoints import (
    ACCEPT_IMAGE,
    BATCH_CONFIRM_PATH,
    BATCH_LIST_PATH,
    COURSE_RESULT_PATH,
    DEFAULT_BASE_URL,
    INDEX_PATH,
    LOGIN_CHECK_PATH,
    NO_ARRANGED_PATH,
    TEACHING_TIME_PATH,
    VCODE_IMAGE_PATH,
    VCODE_TOKEN_PATH,
    VOLUNTEER_PATH,
    build_elective_headers,
    build_login_params,
    build_prelogin_headers,
    build_query_setting_form,
    build_student_headers,
    build_url,
    build_volunteer_form,
    course_query_path,
    normalize_base_url,
    student_profile_path,
)
from ynu_course_assistant.protocol.models import (
    AuthContext,
    BatchInfo,
    CaptchaPayload,
    CourseClass,
    CourseSearchPage,
    CourseType,
    LoginSuccess,
    RawApiOutcome,
    SelectedCourse,
    StudentProfile,
    TimetableEntry,
    TimetableSnapshot,
    parse_bool_field,
    parse_int_field,
    try_parse_int,
)

# Suppress httpx/httpcore request-URL debug/info logs so loginPwd/token never leak.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

AUTH_EXPIRED_KEYWORDS: tuple[str, ...] = (
    "未登录",
    "请重新登录",
    "请先登录",
    "重新登录",
    "登录过期",
    "登录已过期",
    "登录失效",
    "登录已失效",
    "登录状态已失效",
    "登录超时",
    "会话过期",
    "会话已过期",
    "会话失效",
    "会话已失效",
    "会话超时",
    "token过期",
    "token已过期",
    "token失效",
    "token已失效",
    "token无效",
    "身份认证",
    "重新认证",
    "认证失效",
    "认证失败",
    "未授权",
    "session expired",
    "session timeout",
    "token expired",
    "invalid token",
    "login required",
    "not logged in",
)

_AUTH_REDIRECT_LOCATION_KEYWORDS: tuple[str, ...] = (
    "login",
    "index.do",
)

_WAF_RATE_LIMIT_KEYWORDS: tuple[str, ...] = (
    "waf",
    "too many requests",
    "频繁",
    "限流",
    "安全防护",
    "风控",
)

_SECRET_KV_RE = re.compile(
    r"(?i)(loginPwd|token|_WEU|JSESSIONID)=([^&\s;\"'<>]+)",
)

MAX_RESPONSE_BYTES: int = 4 * 1024 * 1024
MAX_CAPTCHA_BYTES: int = 512 * 1024
MAX_RETRY_AFTER_SEC: float = 600.0
DEFAULT_MAX_CONNECTIONS: int = 4
DEFAULT_MAX_KEEPALIVE_CONNECTIONS: int = 2
DEFAULT_KEEPALIVE_EXPIRY_SEC: float = 30.0


def parse_retry_after(header_value: str | None) -> float | None:
    """Parse HTTP Retry-After header (seconds or HTTP-date), clamped to [0, 600]."""
    if not header_value:
        return None
    raw = header_value.strip()
    if not raw:
        return None
    if raw.isascii() and raw.isdigit():
        if len(raw) > 8:
            return MAX_RETRY_AFTER_SEC
        return min(float(int(raw)), MAX_RETRY_AFTER_SEC)
    try:
        numeric = float(raw)
    except ValueError:
        numeric = float("nan")
    if math.isfinite(numeric) and numeric >= 0.0:
        return min(numeric, MAX_RETRY_AFTER_SEC)
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    delta = (parsed.astimezone(UTC) - datetime.now(UTC)).total_seconds()
    if delta <= 0.0:
        return 0.0
    return min(delta, MAX_RETRY_AFTER_SEC)


class YnuProtocolError(Exception):
    """Base exception for YNU undergraduate protocol failures."""


class AuthExpiredSignal(YnuProtocolError):
    """Raised when an upstream response indicates session expiration."""

    def __init__(self, generation: int, detail: str = "Session expired") -> None:
        self.generation = generation
        self.detail = detail
        super().__init__(detail)


class RateLimitSignal(YnuProtocolError):
    """Raised when an upstream response indicates rate-limiting or WAF throttling."""

    def __init__(
        self,
        status_code: int,
        detail: str = "Rate limited",
        retry_after_sec: float | None = None,
    ) -> None:
        self.status_code = status_code
        self.detail = detail
        self.retry_after_sec = retry_after_sec
        super().__init__(detail)


class UpstreamHttpError(YnuProtocolError):
    """Raised on network failures or unexpected non-200 HTTP responses."""

    def __init__(
        self,
        status_code: int | None,
        detail: str = "Upstream HTTP error",
    ) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


class _NoStoreCookiePolicy(http.cookiejar.DefaultCookiePolicy):
    """Cookie policy that prevents httpx from mutating or reusing a shared cookie jar."""

    def set_ok(
        self,
        cookie: http.cookiejar.Cookie,
        request: UrllibRequest,
    ) -> bool:
        return False

    def return_ok(
        self,
        cookie: http.cookiejar.Cookie,
        request: UrllibRequest,
    ) -> bool:
        return False


def _contains_auth_keyword(text: str) -> bool:
    if not text:
        return False
    lowered = text.lower()
    return any(keyword in lowered for keyword in AUTH_EXPIRED_KEYWORDS)


def _is_auth_redirect_location(location: str) -> bool:
    if not location:
        return False
    lowered = location.lower()
    return (
        any(keyword in lowered for keyword in _AUTH_REDIRECT_LOCATION_KEYWORDS)
        or _contains_auth_keyword(location)
    )


def _sanitize_detail(
    text: str,
    *,
    secrets: Sequence[str] = (),
    max_len: int = 200,
) -> str:
    cleaned = text.strip()
    for secret in secrets:
        if secret:
            for variant in dict.fromkeys(
                (secret, quote(secret, safe=""), quote_plus(secret))
            ):
                if variant:
                    cleaned = cleaned.replace(variant, "[REDACTED]")
    cleaned = _SECRET_KV_RE.sub(r"\1=[REDACTED]", cleaned)
    if len(cleaned) > max_len:
        return f"{cleaned[:max_len]}..."
    return cleaned


def _extract_response_cookies(response: httpx.Response) -> dict[str, str]:
    """Extract cookies safely without httpx.CookieConflict; more-specific path wins."""
    extracted: dict[str, str] = {}
    for cookie in sorted(response.cookies.jar, key=lambda c: len(c.path or "")):
        if cookie.name and cookie.value is not None:
            extracted[cookie.name] = cookie.value
    return extracted


def _parse_json_dict(response: httpx.Response) -> dict[str, Any] | None:
    try:
        parsed = response.json()
    except ValueError:
        return None
    if isinstance(parsed, dict):
        return parsed
    return None


def _as_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _parse_course_class(
    tc: Mapping[str, Any],
    *,
    parent: Mapping[str, Any] | None,
    course_type: CourseType,
    batch_code: str,
) -> CourseClass | None:
    parent_map: Mapping[str, Any] = parent if parent is not None else {}

    teaching_class_id = _as_str(
        tc.get("teachingClassID") or tc.get("teachingClassId") or tc.get("JXBID")
    )
    if not teaching_class_id:
        return None

    course_number = _as_str(
        tc.get("courseNumber")
        or tc.get("KCH")
        or parent_map.get("courseNumber")
        or parent_map.get("KCH")
    )
    course_name = _as_str(
        tc.get("courseName")
        or tc.get("KCM")
        or parent_map.get("courseName")
        or parent_map.get("KCM")
    )
    teacher_name = _as_str(
        tc.get("teacherName") or tc.get("SKJS") or parent_map.get("teacherName")
    )
    course_type_code = _as_str(
        tc.get("teachingClassType") or parent_map.get("teachingClassType") or course_type.code
    )

    raw_capacity = (
        tc.get("classCapacity") if tc.get("classCapacity") is not None else tc.get("KRL")
    )
    raw_selected = tc.get("numberOfSelected")
    if raw_selected is None or (isinstance(raw_selected, str) and not raw_selected.strip()):
        raw_selected = tc.get("numberOfFirstVolunteer")

    cap_opt = try_parse_int(raw_capacity)
    sel_opt = try_parse_int(raw_selected)
    capacity = max(0, cap_opt) if cap_opt is not None else 0
    selected_count = max(0, sel_opt) if sel_opt is not None else 0

    raw_is_full = parse_bool_field(tc.get("isFull"))
    if raw_is_full or cap_opt is None or sel_opt is None:
        remain = 0
    else:
        remain = max(0, capacity - selected_count)

    is_full = raw_is_full or (
        cap_opt is not None and sel_opt is not None and capacity > 0 and remain == 0
    )

    raw_conflict = (
        tc.get("isConflict")
        if tc.get("isConflict") is not None
        else parent_map.get("isConflict")
    )
    is_conflict = parse_bool_field(raw_conflict)
    conflict_desc = _as_str(tc.get("conflictDesc") or parent_map.get("conflictDesc"))
    teaching_place = _as_str(
        tc.get("teachingPlace") or tc.get("SKSJDD") or parent_map.get("teachingPlace")
    )
    raw_credit = (
        tc.get("credit")
        if tc.get("credit") is not None
        else (
            parent_map.get("credit")
            if parent_map.get("credit") is not None
            else (tc.get("XF") if tc.get("XF") is not None else parent_map.get("XF"))
        )
    )
    credit = _as_str(raw_credit)
    resolved_batch = _as_str(tc.get("electiveBatchCode") or batch_code)

    return CourseClass(
        teaching_class_id=teaching_class_id,
        course_number=course_number,
        course_name=course_name,
        teacher_name=teacher_name,
        course_type_code=course_type_code,
        capacity=capacity,
        selected_count=selected_count,
        remain=remain,
        is_full=is_full,
        is_conflict=is_conflict,
        conflict_desc=conflict_desc,
        teaching_place=teaching_place,
        credit=credit,
        batch_code=resolved_batch,
    )


def _extract_batch_info(item: Mapping[str, Any]) -> BatchInfo | None:
    code = _as_str(item.get("code") or item.get("electiveBatchCode"))
    if not code:
        return None
    name = _as_str(item.get("name") or item.get("electiveBatchName"))
    begin_time = _as_str(item.get("beginTime"))
    end_time = _as_str(item.get("endTime"))
    current_time = _as_str(item.get("currentTime"))
    type_name = _as_str(item.get("typeName"))

    is_open = parse_bool_field(item.get("active")) or parse_bool_field(item.get("isOpen"))
    if not is_open and begin_time and end_time and current_time:
        is_open = begin_time <= current_time <= end_time

    return BatchInfo(
        code=code,
        name=name,
        begin_time=begin_time,
        end_time=end_time,
        is_open=is_open,
        type_name=type_name,
    )


class YnuApiClient:
    """Async HTTP client implementing the verified YNU undergraduate wire contract."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        verify_tls: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_sec: float = 10.0,
        *,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
        max_captcha_bytes: int = MAX_CAPTCHA_BYTES,
        on_latency: Callable[[float], None] | None = None,
    ) -> None:
        self.base_url = normalize_base_url(base_url)
        self.verify_tls = verify_tls
        self.timeout_sec = timeout_sec
        self.max_response_bytes = max_response_bytes
        self.max_captcha_bytes = max_captcha_bytes
        self._clock_offset_ms: int = 0
        self._last_latency_ms: float | None = None
        self._latency_observers: list[Callable[[float], None]] = []
        if on_latency is not None:
            self._latency_observers.append(on_latency)

        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)

        self._client = self._build_http_client(transport)

    def _build_http_client(
        self,
        transport: httpx.AsyncBaseTransport | None,
    ) -> httpx.AsyncClient:
        isolated_jar = http.cookiejar.CookieJar(policy=_NoStoreCookiePolicy())
        connect_timeout = min(5.0, self.timeout_sec)
        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(
                connect=connect_timeout,
                read=self.timeout_sec,
                write=connect_timeout,
                pool=connect_timeout,
            ),
            "limits": httpx.Limits(
                max_connections=DEFAULT_MAX_CONNECTIONS,
                max_keepalive_connections=DEFAULT_MAX_KEEPALIVE_CONNECTIONS,
                keepalive_expiry=DEFAULT_KEEPALIVE_EXPIRY_SEC,
            ),
            "follow_redirects": False,
            "cookies": isolated_jar,
            "trust_env": False,
        }
        if transport is not None:
            client_kwargs["transport"] = transport
        elif self.verify_tls:
            client_kwargs["verify"] = ssl.create_default_context(cafile=certifi.where())
        else:
            client_kwargs["verify"] = False
        return httpx.AsyncClient(**client_kwargs)

    async def replace_transport(
        self,
        transport: httpx.AsyncBaseTransport | None,
    ) -> None:
        """Swap underlying HTTP transport cleanly (used for live mock <-> real switching)."""
        old_client = self._client
        self._client = self._build_http_client(transport)
        self._clock_offset_ms = 0
        self._last_latency_ms = None
        await old_client.aclose()

    @property
    def last_latency_ms(self) -> float | None:
        return self._last_latency_ms

    @property
    def clock_offset_ms(self) -> int:
        return self._clock_offset_ms

    def register_latency_observer(self, callback: Callable[[float], None]) -> None:
        """Register a synchronous callback invoked with upstream RTT in milliseconds."""
        if callback not in self._latency_observers:
            self._latency_observers.append(callback)

    def _notify_latency(self, latency_ms: float) -> None:
        self._last_latency_ms = latency_ms
        for cb in list(self._latency_observers):
            with contextlib.suppress(Exception):
                cb(latency_ms)

    async def _send_bounded(
        self,
        method: str,
        url: str,
        *,
        max_bytes: int,
        params: Mapping[str, str] | None = None,
        data: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        record_latency: bool = True,
    ) -> httpx.Response:
        """Send an upstream HTTP request with strict response-body size bounds."""
        started = time.perf_counter()
        async with self._client.stream(
            method,
            url,
            params=params,
            data=data,
            headers=headers,
            follow_redirects=False,
        ) as stream_resp:
            raw_cl = stream_resp.headers.get("content-length", "").strip()
            if raw_cl.isascii() and raw_cl.isdigit() and int(raw_cl) > max_bytes:
                raise UpstreamHttpError(
                    status_code=stream_resp.status_code,
                    detail=f"Upstream response exceeded safe size limit ({max_bytes} bytes)",
                )
            buf = bytearray()
            async for chunk in stream_resp.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise UpstreamHttpError(
                        status_code=stream_resp.status_code,
                        detail=f"Upstream response exceeded safe size limit ({max_bytes} bytes)",
                    )
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            if record_latency:
                self._notify_latency(latency_ms)
            return httpx.Response(
                status_code=stream_resp.status_code,
                headers=stream_resp.headers,
                content=bytes(buf),
                request=stream_resp.request,
            )

    @classmethod
    def from_config(
        cls,
        config: AppConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_sec: float = 10.0,
    ) -> YnuApiClient:
        """Build a YnuApiClient from validated AppConfig."""
        return cls(
            base_url=config.base_url,
            verify_tls=config.verify_tls,
            transport=transport,
            timeout_sec=timeout_sec,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> YnuApiClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    def _now_ms(self) -> int:
        return int(time.time() * 1000) + self._clock_offset_ms

    @staticmethod
    def _extract_clock_offset_ms(date_header: str | None) -> int:
        if not date_header:
            return 0
        try:
            server_dt = parsedate_to_datetime(date_header)
        except (TypeError, ValueError, OverflowError):
            return 0
        if server_dt.tzinfo is None:
            server_dt = server_dt.replace(tzinfo=UTC)
        server_ms = int(server_dt.timestamp() * 1000)
        local_ms = int(time.time() * 1000)
        return server_ms - local_ms

    @staticmethod
    def is_auth_expired_response(
        status_code: int,
        location: str,
        body_text: str,
        data: dict[str, Any] | None,
    ) -> bool:
        """Classify whether an upstream HTTP/JSON response signals session expiration."""
        if status_code in (302, 401):
            return True
        if status_code in (301, 303, 307, 308) and _is_auth_redirect_location(location):
            return True
        if status_code == 403:
            return _is_auth_redirect_location(location) or _contains_auth_keyword(body_text)

        if status_code == 200:
            if data is not None:
                code = _as_str(data.get("code"))
                if code == "-1":
                    return True
                if code != "1":
                    msg = _as_str(data.get("msg") or data.get("message"))
                    if _contains_auth_keyword(msg):
                        return True
                return False
            return _contains_auth_keyword(body_text)

        return False

    @staticmethod
    def is_rate_limit_response(
        status_code: int,
        location: str,
        body_text: str,
    ) -> bool:
        """Classify whether an upstream HTTP response signals rate limiting / WAF."""
        if status_code == 429:
            return True
        if status_code == 403:
            return not (
                _is_auth_redirect_location(location) or _contains_auth_keyword(body_text)
            )
        return False

    async def probe_reachability(self) -> tuple[bool, int | None, float, int, str]:
        """Probe /*default/index.do for reachability, latency, and HTTP Date clock offset."""
        url = build_url(self.base_url, INDEX_PATH)
        headers = build_prelogin_headers(self.base_url)
        started = time.perf_counter()
        try:
            resp = await self._send_bounded(
                "GET",
                url,
                max_bytes=self.max_response_bytes,
                headers=headers,
            )
        except UpstreamHttpError as exc:
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            return (False, exc.status_code, latency_ms, 0, exc.detail)
        except httpx.HTTPError as exc:
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            logger.warning("Reachability probe failed: %s", type(exc).__name__)
            return (False, None, latency_ms, 0, f"Cannot reach server: {type(exc).__name__}")

        latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
        offset_ms = self._extract_clock_offset_ms(resp.headers.get("Date"))
        self._clock_offset_ms = offset_ms
        reachable = resp.status_code < 500
        detail = (
            f"OK (HTTP {resp.status_code})"
            if reachable
            else f"Upstream server error (HTTP {resp.status_code})"
        )
        return (reachable, resp.status_code, latency_ms, offset_ms, detail)

    async def sync_clock(self) -> int:
        """Synchronize local timestamp offset from the server HTTP Date header."""
        url = build_url(self.base_url, INDEX_PATH)
        headers = build_prelogin_headers(self.base_url)
        try:
            resp = await self._send_bounded(
                "GET",
                url,
                max_bytes=self.max_response_bytes,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            logger.warning("Clock sync failed: %s", type(exc).__name__)
            raise UpstreamHttpError(
                status_code=None,
                detail=f"Clock sync failed: {type(exc).__name__}",
            ) from None

        self._clock_offset_ms = self._extract_clock_offset_ms(resp.headers.get("Date"))
        return self._clock_offset_ms

    async def fetch_captcha(self) -> CaptchaPayload:
        """Fetch initial session cookie, vtoken, and raw CAPTCHA image bytes."""
        cookies: dict[str, str] = {}

        # Step 0: initialize cookie + opportunistic clock sync
        index_url = build_url(self.base_url, INDEX_PATH)
        try:
            idx_resp = await self._send_bounded(
                "GET",
                index_url,
                max_bytes=self.max_response_bytes,
                headers=build_prelogin_headers(self.base_url),
            )
        except httpx.HTTPError as exc:
            raise UpstreamHttpError(
                status_code=None,
                detail=f"CAPTCHA init request failed: {type(exc).__name__}",
            ) from None
        if self.is_rate_limit_response(
            idx_resp.status_code,
            idx_resp.headers.get("Location", ""),
            idx_resp.text,
        ):
            raise RateLimitSignal(
                status_code=idx_resp.status_code,
                detail=f"CAPTCHA init rate limited (HTTP {idx_resp.status_code})",
                retry_after_sec=parse_retry_after(idx_resp.headers.get("Retry-After")),
            )
        if idx_resp.status_code >= 500:
            raise UpstreamHttpError(
                status_code=idx_resp.status_code,
                detail=f"CAPTCHA init returned HTTP {idx_resp.status_code}",
            )
        if idx_resp.headers.get("Date"):
            self._clock_offset_ms = self._extract_clock_offset_ms(idx_resp.headers.get("Date"))
        cookies.update(_extract_response_cookies(idx_resp))

        # Step 1: request CAPTCHA token (vtoken)
        vcode_url = build_url(self.base_url, VCODE_TOKEN_PATH)
        try:
            vcode_resp = await self._send_bounded(
                "GET",
                vcode_url,
                max_bytes=self.max_response_bytes,
                params={"timestamp": str(self._now_ms())},
                headers=build_prelogin_headers(self.base_url, cookies, xhr=True),
            )
        except httpx.HTTPError as exc:
            raise UpstreamHttpError(
                status_code=None,
                detail=f"CAPTCHA token request failed: {type(exc).__name__}",
            ) from None
        cookies.update(_extract_response_cookies(vcode_resp))

        if self.is_rate_limit_response(
            vcode_resp.status_code,
            vcode_resp.headers.get("Location", ""),
            vcode_resp.text,
        ):
            raise RateLimitSignal(
                status_code=vcode_resp.status_code,
                detail=f"CAPTCHA token rate limited (HTTP {vcode_resp.status_code})",
                retry_after_sec=parse_retry_after(vcode_resp.headers.get("Retry-After")),
            )
        if vcode_resp.status_code != 200:
            raise UpstreamHttpError(
                status_code=vcode_resp.status_code,
                detail=f"CAPTCHA token endpoint returned HTTP {vcode_resp.status_code}",
            )
        vcode_json = _parse_json_dict(vcode_resp)
        if vcode_json is None:
            raise UpstreamHttpError(
                status_code=vcode_resp.status_code,
                detail="CAPTCHA token response was not valid JSON",
            )
        data_node = vcode_json.get("data")
        data_dict = data_node if isinstance(data_node, dict) else {}
        vtoken = _as_str(
            data_dict.get("token")
            or data_dict.get("vtoken")
            or vcode_json.get("vtoken")
            or vcode_json.get("token")
        )
        if not vtoken:
            raise YnuProtocolError("CAPTCHA token response missing vtoken")

        # Step 2: download raw CAPTCHA image bytes
        img_url = build_url(self.base_url, VCODE_IMAGE_PATH)
        try:
            img_resp = await self._send_bounded(
                "GET",
                img_url,
                max_bytes=self.max_captcha_bytes,
                params={"vtoken": vtoken},
                headers=build_prelogin_headers(self.base_url, cookies, accept=ACCEPT_IMAGE),
            )
        except httpx.HTTPError as exc:
            raise UpstreamHttpError(
                status_code=None,
                detail=f"CAPTCHA image request failed: {type(exc).__name__}",
            ) from None
        cookies.update(_extract_response_cookies(img_resp))

        if img_resp.status_code != 200:
            if self.is_rate_limit_response(
                img_resp.status_code,
                img_resp.headers.get("Location", ""),
                img_resp.text,
            ):
                raise RateLimitSignal(
                    status_code=img_resp.status_code,
                    detail=f"CAPTCHA image rate limited (HTTP {img_resp.status_code})",
                    retry_after_sec=parse_retry_after(img_resp.headers.get("Retry-After")),
                )
            raise UpstreamHttpError(
                status_code=img_resp.status_code,
                detail=f"CAPTCHA image endpoint returned HTTP {img_resp.status_code}",
            )
        content_type = img_resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type and not (
            content_type.startswith("image/") or content_type == "application/octet-stream"
        ):
            lowered_body = img_resp.text.lower()
            if any(keyword in lowered_body for keyword in _WAF_RATE_LIMIT_KEYWORDS):
                raise RateLimitSignal(
                    status_code=img_resp.status_code,
                    detail="CAPTCHA image blocked by WAF/rate limit",
                )
            raise UpstreamHttpError(
                status_code=img_resp.status_code,
                detail=f"CAPTCHA image endpoint returned unexpected Content-Type: {content_type}",
            )
        if not img_resp.content:
            raise UpstreamHttpError(
                status_code=img_resp.status_code,
                detail="CAPTCHA image endpoint returned empty body",
            )
        return CaptchaPayload(
            vtoken=vtoken,
            image_bytes=img_resp.content,
            cookies=cookies,
        )

    async def submit_login(
        self,
        vtoken: str,
        cookies: dict[str, str],
        student_code: str,
        password: str,
        verify_code: str,
    ) -> LoginSuccess:
        """Submit manual CAPTCHA login. Never logs URL, password, or raw network errors."""
        url = build_url(self.base_url, LOGIN_CHECK_PATH)
        params = build_login_params(
            timestamp_ms=self._now_ms(),
            student_code=student_code,
            password=password,
            verify_code=verify_code,
            vtoken=vtoken,
        )
        headers = build_prelogin_headers(self.base_url, cookies, xhr=True)

        try:
            resp = await self._send_bounded(
                "GET",
                url,
                max_bytes=self.max_response_bytes,
                params=params,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            logger.warning("Login request failed: %s", type(exc).__name__)
            raise UpstreamHttpError(
                status_code=None,
                detail=f"Login request failed: {type(exc).__name__}",
            ) from None

        raw_location = resp.headers.get("Location", "")
        if self.is_rate_limit_response(resp.status_code, raw_location, resp.text):
            raise RateLimitSignal(
                status_code=resp.status_code,
                detail=f"Login rate limited (HTTP {resp.status_code})",
                retry_after_sec=parse_retry_after(resp.headers.get("Retry-After")),
            )
        if resp.status_code != 200:
            raise UpstreamHttpError(
                status_code=resp.status_code,
                detail=f"Login failed with HTTP {resp.status_code}",
            )

        payload = _parse_json_dict(resp)
        if payload is None:
            raise UpstreamHttpError(
                status_code=resp.status_code,
                detail="Login response was not valid JSON",
            )

        if _as_str(payload.get("code")) != "1":
            msg = _sanitize_detail(
                _as_str(payload.get("msg") or payload.get("message") or "Login rejected"),
                secrets=(password,),
            )
            raise YnuProtocolError(msg)

        data_node = payload.get("data")
        data_dict = data_node if isinstance(data_node, dict) else {}
        token = _as_str(data_dict.get("token") or payload.get("token"))
        if not token:
            raise YnuProtocolError("Login response missing session token")

        merged_cookies = {**cookies, **_extract_response_cookies(resp)}
        return LoginSuccess(
            token=token,
            cookie_weu=merged_cookies.get("_WEU", ""),
            cookie_jsessionid=merged_cookies.get("JSESSIONID", ""),
        )

    async def _request_authenticated(
        self,
        method: str,
        relative_path: str,
        creds: AuthContext,
        *,
        is_elective: bool,
        params: Mapping[str, str] | None = None,
        data: Mapping[str, str] | None = None,
    ) -> RawApiOutcome:
        """Execute an authenticated request with strict secret redaction & signal classification."""
        url = build_url(self.base_url, relative_path)
        headers = (
            build_elective_headers(self.base_url, creds)
            if is_elective
            else build_student_headers(self.base_url, creds)
        )
        secrets = (creds.token, creds.cookie_weu, creds.cookie_jsessionid)

        try:
            resp = await self._send_bounded(
                method,
                url,
                max_bytes=self.max_response_bytes,
                params=params,
                data=data,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            logger.warning(
                "Upstream request to %s failed: %s",
                relative_path,
                type(exc).__name__,
            )
            raise UpstreamHttpError(
                status_code=None,
                detail=f"Upstream request to {relative_path} failed: {type(exc).__name__}",
            ) from None

        raw_location = resp.headers.get("Location", "")
        raw_text = resp.text
        parsed_json = _parse_json_dict(resp)

        outcome = RawApiOutcome(
            http_status=resp.status_code,
            generation=creds.generation,
            json_body=parsed_json,
            text_snippet=_sanitize_detail(raw_text, secrets=secrets),
            is_redirect=300 <= resp.status_code < 400,
            redirect_location=_sanitize_detail(raw_location, secrets=secrets),
        )

        if self.is_auth_expired_response(resp.status_code, raw_location, raw_text, parsed_json):
            msg = ""
            if parsed_json is not None:
                msg = _sanitize_detail(
                    _as_str(parsed_json.get("msg") or parsed_json.get("message")),
                    secrets=secrets,
                )
            detail = msg or f"Auth expired (HTTP {resp.status_code})"
            raise AuthExpiredSignal(generation=creds.generation, detail=detail)

        if self.is_rate_limit_response(resp.status_code, raw_location, raw_text):
            raise RateLimitSignal(
                status_code=resp.status_code,
                detail=f"Rate limited by upstream (HTTP {resp.status_code})",
                retry_after_sec=parse_retry_after(resp.headers.get("Retry-After")),
            )

        if resp.status_code != 200:
            raise UpstreamHttpError(
                status_code=resp.status_code,
                detail=f"Upstream {relative_path} returned HTTP {resp.status_code}",
            )

        if outcome.json_body is None:
            raise UpstreamHttpError(
                status_code=resp.status_code,
                detail=f"Upstream {relative_path} returned non-JSON response",
            )

        return outcome

    async def get_student_profile(
        self,
        creds: AuthContext,
        student_code: str,
    ) -> StudentProfile:
        """Fetch student campus and active batch info from /student/{student_code}.do."""
        outcome = await self._request_authenticated(
            "GET",
            student_profile_path(student_code),
            creds,
            is_elective=False,
            params={"timestamp": str(self._now_ms())},
        )
        payload = outcome.json_body or {}
        if payload.get("code") is not None and _as_str(payload.get("code")) != "1":
            raise YnuProtocolError(
                _sanitize_detail(
                    _as_str(payload.get("msg") or "Failed to load student profile"),
                    secrets=(creds.token, creds.cookie_weu, creds.cookie_jsessionid),
                )
            )

        data_node = payload.get("data")
        data = data_node if isinstance(data_node, dict) else {}

        campus = _as_str(data.get("campus") or "02")
        default_campus_name = "东陆校区" if campus == "01" else "呈贡校区"
        campus_name = _as_str(data.get("campusName") or default_campus_name)

        batch_code = _as_str(data.get("electiveBatchCode") or data.get("batchCode"))
        batch_name = _as_str(data.get("electiveBatchName") or data.get("batchName"))

        if not batch_code:
            elective_batch = data.get("electiveBatch")
            if isinstance(elective_batch, dict):
                batch_code = _as_str(
                    elective_batch.get("code") or elective_batch.get("electiveBatchCode")
                )
                batch_name = _as_str(
                    elective_batch.get("name") or elective_batch.get("electiveBatchName")
                )

        if not batch_code:
            raw_batch_list = data.get("electiveBatchList")
            if isinstance(raw_batch_list, list):
                parsed_batches = [
                    b
                    for item in raw_batch_list
                    if isinstance(item, dict) and (b := _extract_batch_info(item)) is not None
                ]
                chosen = next((b for b in parsed_batches if b.is_open), None) or (
                    parsed_batches[0] if parsed_batches else None
                )
                if chosen is not None:
                    batch_code = chosen.code
                    batch_name = chosen.name

        return StudentProfile(
            student_code=student_code,
            campus=campus,
            campus_name=campus_name,
            batch_code=batch_code,
            batch_name=batch_name,
        )

    async def list_batches(self, creds: AuthContext) -> list[BatchInfo]:
        """List available course selection batches from /elective/batch.do."""
        outcome = await self._request_authenticated(
            "GET",
            BATCH_LIST_PATH,
            creds,
            is_elective=True,
            params={"timestamp": str(self._now_ms())},
        )
        payload = outcome.json_body or {}
        if payload.get("code") is not None and _as_str(payload.get("code")) != "1":
            raise YnuProtocolError(
                _sanitize_detail(
                    _as_str(payload.get("msg") or "Failed to list batches"),
                    secrets=(creds.token, creds.cookie_weu, creds.cookie_jsessionid),
                )
            )

        raw_items = payload.get("dataList")
        if not isinstance(raw_items, list):
            fallback = payload.get("data")
            raw_items = fallback if isinstance(fallback, list) else []

        result: list[BatchInfo] = []
        for item in raw_items:
            if isinstance(item, dict):
                batch = _extract_batch_info(item)
                if batch is not None:
                    result.append(batch)
        return result

    async def confirm_batch(
        self,
        creds: AuthContext,
        student_code: str,
        batch_code: str,
    ) -> bool:
        """Confirm active selection round via POST /student/xklcqr.do."""
        outcome = await self._request_authenticated(
            "POST",
            BATCH_CONFIRM_PATH,
            creds,
            is_elective=False,
            data={
                "electiveBatchCode": batch_code,
                "studentCode": student_code,
            },
        )
        payload = outcome.json_body or {}
        code = _as_str(payload.get("code"))
        msg = _as_str(payload.get("msg") or payload.get("message"))
        return code == "1" or "已确认" in msg

    async def query_courses(
        self,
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
        """Query one page of courses for any of the 5 YNU categories."""
        form = build_query_setting_form(
            student_code=student_code,
            campus=campus,
            batch_code=batch_code,
            course_type=course_type,
            query_content=query_content,
            page_number=page_number,
            page_size=page_size,
        )
        outcome = await self._request_authenticated(
            "POST",
            course_query_path(course_type),
            creds,
            is_elective=True,
            data=form,
        )
        payload = outcome.json_body or {}
        if payload.get("code") is not None and _as_str(payload.get("code")) != "1":
            raise YnuProtocolError(
                _sanitize_detail(
                    _as_str(payload.get("msg") or "Course query failed"),
                    secrets=(creds.token, creds.cookie_weu, creds.cookie_jsessionid),
                )
            )

        raw_list = payload.get("dataList")
        if not isinstance(raw_list, list):
            raw_list = []

        items: list[CourseClass] = []
        for entry in raw_list:
            if not isinstance(entry, dict):
                continue
            tc_list = entry.get("tcList")
            if isinstance(tc_list, list) and tc_list:
                for tc in tc_list:
                    if isinstance(tc, dict):
                        parsed = _parse_course_class(
                            tc,
                            parent=entry,
                            course_type=course_type,
                            batch_code=batch_code,
                        )
                        if parsed is not None:
                            items.append(parsed)
            else:
                parsed = _parse_course_class(
                    entry,
                    parent=None,
                    course_type=course_type,
                    batch_code=batch_code,
                )
                if parsed is not None:
                    items.append(parsed)

        total_count = parse_int_field(payload.get("totalCount"), default=0)
        if total_count == 0 and items:
            total_count = len(raw_list)

        return CourseSearchPage(
            items=items,
            total_count=total_count,
            page_number=page_number,
            page_size=page_size,
            raw_row_count=len(raw_list),
        )

    async def submit_selection(
        self,
        creds: AuthContext,
        *,
        student_code: str,
        campus: str,
        batch_code: str,
        teaching_class_id: str,
        course_type: CourseType,
    ) -> tuple[str, str]:
        """Submit an add-only course selection via POST /elective/volunteer.do."""
        form = build_volunteer_form(
            student_code=student_code,
            campus=campus,
            batch_code=batch_code,
            teaching_class_id=teaching_class_id,
            course_type=course_type,
        )
        outcome = await self._request_authenticated(
            "POST",
            VOLUNTEER_PATH,
            creds,
            is_elective=True,
            data=form,
        )
        payload = outcome.json_body or {}
        code = _as_str(payload.get("code"))
        msg = _sanitize_detail(
            _as_str(payload.get("msg") or payload.get("message")),
            secrets=(creds.token, creds.cookie_weu, creds.cookie_jsessionid),
        )
        return (code, msg)

    async def list_selected_courses(
        self,
        creds: AuthContext,
        *,
        student_code: str,
        batch_code: str,
    ) -> list[SelectedCourse]:
        """Fetch authoritative enrolled courses from GET /elective/courseResult.do."""
        outcome = await self._request_authenticated(
            "GET",
            COURSE_RESULT_PATH,
            creds,
            is_elective=True,
            params={
                "timestamp": str(self._now_ms()),
                "studentCode": student_code,
                "electiveBatchCode": batch_code,
            },
        )
        payload = outcome.json_body or {}
        if payload.get("code") is not None and _as_str(payload.get("code")) != "1":
            raise YnuProtocolError(
                _sanitize_detail(
                    _as_str(payload.get("msg") or "Failed to load selected courses"),
                    secrets=(creds.token, creds.cookie_weu, creds.cookie_jsessionid),
                )
            )

        raw_list = payload.get("dataList")
        if not isinstance(raw_list, list):
            fallback = payload.get("data")
            raw_list = fallback if isinstance(fallback, list) else []

        results: list[SelectedCourse] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            tc_id = _as_str(
                item.get("teachingClassID") or item.get("teachingClassId") or item.get("JXBID")
            )
            if not tc_id:
                continue
            results.append(
                SelectedCourse(
                    teaching_class_id=tc_id,
                    course_name=_as_str(item.get("courseName") or item.get("KCM")),
                    teacher_name=_as_str(item.get("teacherName") or item.get("SKJS")),
                    teaching_place=_as_str(item.get("teachingPlace") or item.get("SKSJDD")),
                    credit=_as_str(
                        item.get("credit") if item.get("credit") is not None else item.get("XF")
                    ),
                    course_type_name=_as_str(
                        item.get("courseTypeName") or item.get("teachingClassTypeName")
                    ),
                    campus_name=_as_str(item.get("campusName")),
                    is_conflict=parse_bool_field(item.get("isConflict")),
                    conflict_desc=_as_str(item.get("conflictDesc")),
                )
            )
        return results

    async def get_timetable(
        self,
        creds: AuthContext,
        *,
        student_code: str,
        batch_code: str,
        between_requests: Callable[[], Awaitable[None]] | None = None,
    ) -> TimetableSnapshot:
        """Fetch read-only arranged and unarranged timetable snapshots."""
        common_params = {
            "studentCode": student_code,
            "electiveBatchCode": batch_code,
        }
        arranged_outcome = await self._request_authenticated(
            "GET",
            TEACHING_TIME_PATH,
            creds,
            is_elective=True,
            params={"timestamp": str(self._now_ms()), **common_params},
        )
        arranged_payload = arranged_outcome.json_body or {}
        if (
            arranged_payload.get("code") is not None
            and _as_str(arranged_payload.get("code")) != "1"
        ):
            raise YnuProtocolError(
                _sanitize_detail(
                    _as_str(arranged_payload.get("msg") or "Failed to load timetable"),
                    secrets=(creds.token, creds.cookie_weu, creds.cookie_jsessionid),
                )
            )

        if between_requests is not None:
            await between_requests()

        unarranged_outcome = await self._request_authenticated(
            "GET",
            NO_ARRANGED_PATH,
            creds,
            is_elective=True,
            params={"timestamp": str(self._now_ms()), **common_params},
        )
        unarranged_payload = unarranged_outcome.json_body or {}
        if (
            unarranged_payload.get("code") is not None
            and _as_str(unarranged_payload.get("code")) != "1"
        ):
            raise YnuProtocolError(
                _sanitize_detail(
                    _as_str(
                        unarranged_payload.get("msg") or "Failed to load unarranged timetable"
                    ),
                    secrets=(creds.token, creds.cookie_weu, creds.cookie_jsessionid),
                )
            )

        raw_arranged = arranged_payload.get("dataList")
        if not isinstance(raw_arranged, list):
            fallback_a = arranged_payload.get("data")
            raw_arranged = fallback_a if isinstance(fallback_a, list) else []

        arranged: list[TimetableEntry] = []
        for item in raw_arranged:
            if not isinstance(item, dict):
                continue
            arranged.append(
                TimetableEntry(
                    day_of_week=parse_int_field(
                        item.get("dayOfWeek")
                        if item.get("dayOfWeek") is not None
                        else item.get("SKXQ"),
                        default=0,
                    ),
                    begin_section=parse_int_field(
                        item.get("beginSection")
                        if item.get("beginSection") is not None
                        else item.get("KSJC"),
                        default=0,
                    ),
                    end_section=parse_int_field(
                        item.get("endSection")
                        if item.get("endSection") is not None
                        else item.get("JSJC"),
                        default=0,
                    ),
                    course_name=_as_str(item.get("courseName") or item.get("KCM")),
                    teacher_name=_as_str(item.get("teacherName") or item.get("SKJS")),
                    teaching_place=_as_str(item.get("teachingPlace") or item.get("JASMC")),
                    weeks=_as_str(
                        item.get("weekName") or item.get("weeks") or item.get("ZCMC")
                    ),
                )
            )

        raw_unarranged = unarranged_payload.get("dataList")
        if not isinstance(raw_unarranged, list):
            fallback_u = unarranged_payload.get("data")
            raw_unarranged = fallback_u if isinstance(fallback_u, list) else []

        unarranged: list[dict[str, str]] = []
        for item in raw_unarranged:
            if isinstance(item, dict):
                unarranged.append({str(k): _as_str(v) for k, v in item.items()})

        return TimetableSnapshot(arranged=arranged, unarranged=unarranged)


__all__ = [
    "AUTH_EXPIRED_KEYWORDS",
    "AuthExpiredSignal",
    "RateLimitSignal",
    "UpstreamHttpError",
    "YnuApiClient",
    "YnuProtocolError",
]
