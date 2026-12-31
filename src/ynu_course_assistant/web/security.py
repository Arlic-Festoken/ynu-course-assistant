from __future__ import annotations

import hashlib
import hmac
import ipaddress
import math
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlparse

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ynu_course_assistant.config import AppConfig

LAN_SESSION_COOKIE_NAME: str = "ynu_lan_session"
MAX_PIN_FAILURES: int = 5
PIN_LOCKOUT_SECONDS: float = 300.0
MAX_REQUEST_BODY_BYTES: int = 64 * 1024
MAX_LAN_API_REQUESTS_PER_MINUTE: int = 90
_LAN_FLOOD_WINDOW_SEC: float = 60.0
_MAX_TRACKED_IPS: int = 1024

SECURITY_RESPONSE_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (
        b"content-security-policy",
        b"default-src 'self'; img-src 'self' data:; style-src 'self'; "
        b"script-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
        b"base-uri 'self'; form-action 'self'",
    ),
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
)

ALLOWED_LOCAL_HOSTS: frozenset[str] = frozenset(
    {"127.0.0.1", "localhost", "::1", "[::1]", "testserver"}
)
LOOPBACK_CLIENT_NAMES: frozenset[str] = frozenset(
    {"127.0.0.1", "::1", "localhost", "testclient"}
)
_PUBLIC_STATIC_EXACT_PATHS: frozenset[str] = frozenset(
    {"/", "/index.html", "/app.css", "/app.js", "/favicon.ico"}
)

LOCAL_HOST_FORBIDDEN_DETAIL: str = (
    "Forbidden non-loopback client or Host header in local-only mode"
)
INVALID_HOST_DETAIL: str = "Invalid or missing Host header"
LAN_AUTH_REQUIRED_DETAIL: str = "LAN PIN authentication required"
LAN_READONLY_DETAIL: str = (
    "当前为局域网只读模式，请在电脑本机（127.0.0.1）执行登录或写操作"
)
CROSS_ORIGIN_FORBIDDEN_DETAIL: str = "Cross-origin write request rejected"
PAYLOAD_TOO_LARGE_DETAIL: str = "请求体过大，已拒绝以保护本地服务"
LAN_FLOOD_DETAIL: str = "局域网请求过于频繁，已触发本地限流保护，请稍后再试"


def _parse_valid_port(port_str: str) -> int | None:
    if (
        not port_str
        or len(port_str) > 5
        or not port_str.isascii()
        or not port_str.isdigit()
    ):
        return None
    port = int(port_str)
    if not (1 <= port <= 65535):
        return None
    return port


def extract_host_hostname(host_header: str) -> str | None:
    """Strictly extract the lowercase hostname from an HTTP Host header."""
    if not host_header:
        return None
    if any(ch.isspace() or ch in "@/?#\\" for ch in host_header):
        return None

    lowered = host_header.lower()
    if lowered.startswith("["):
        closing = lowered.find("]")
        if closing == -1:
            return None
        ipv6_host = lowered[: closing + 1]
        remainder = lowered[closing + 1 :]
        if remainder:
            if not remainder.startswith(":"):
                return None
            if _parse_valid_port(remainder[1:]) is None:
                return None
        return ipv6_host

    colon_count = lowered.count(":")
    if colon_count == 0:
        return lowered
    if colon_count == 1:
        hostname, port_str = lowered.split(":", 1)
        if not hostname or _parse_valid_port(port_str) is None:
            return None
        return hostname

    # Bare IPv6 loopback without brackets (rare, but explicitly allow ::1 only).
    if lowered == "::1":
        return "::1"
    return None


def is_loopback_ip(client_ip: str) -> bool:
    """Return True only for genuine loopback peer addresses (never spoofable headers)."""
    cleaned = client_ip.strip().lower()
    if not cleaned:
        return False
    if cleaned in LOOPBACK_CLIENT_NAMES:
        return True
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return addr.is_loopback


def extract_client_ip(request: Request) -> str:
    """Extract the peer IP strictly from ASGI scope['client'] (ignores X-Forwarded-For)."""
    if request.client is None or not request.client.host:
        return ""
    return request.client.host.strip()


def _is_public_static_path(path: str) -> bool:
    if not path.startswith("/"):
        return False
    segments = path.split("/")
    if ".." in segments:
        return False
    if path in _PUBLIC_STATIC_EXACT_PATHS:
        return True
    return path.startswith("/static/")


@dataclass
class _AttemptRecord:
    failures: int = 0
    locked_until: float | None = None
    last_seen: float = 0.0


class LanAuthGuard:
    """Host-header DNS-rebinding guard, LAN PIN authenticator, and --lan-readonly enforcer."""

    def __init__(
        self,
        config: AppConfig,
        *,
        pin: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        max_failures: int = MAX_PIN_FAILURES,
        lockout_sec: float = PIN_LOCKOUT_SECONDS,
        signing_key: bytes | None = None,
        cookie_name: str = LAN_SESSION_COOKIE_NAME,
        max_body_bytes: int = MAX_REQUEST_BODY_BYTES,
        max_lan_rpm: int = MAX_LAN_API_REQUESTS_PER_MINUTE,
    ) -> None:
        if max_failures < 1:
            raise ValueError(f"max_failures must be >= 1, got {max_failures}")
        if not math.isfinite(lockout_sec) or lockout_sec <= 0.0:
            raise ValueError(f"lockout_sec must be finite and > 0, got {lockout_sec}")
        if max_body_bytes < 1024:
            raise ValueError(f"max_body_bytes must be >= 1024, got {max_body_bytes}")
        if max_lan_rpm < 10:
            raise ValueError(f"max_lan_rpm must be >= 10, got {max_lan_rpm}")

        self._config = config
        self._clock = clock
        self._max_failures = max_failures
        self._lockout_sec = lockout_sec
        self._cookie_name = cookie_name
        self._max_body_bytes = max_body_bytes
        self._max_lan_rpm = max_lan_rpm
        self._lock = threading.Lock()
        self._attempts: dict[str, _AttemptRecord] = {}
        self._lan_request_windows: dict[str, deque[float]] = {}

        if config.lan:
            if pin is not None:
                cleaned_pin = pin.strip()
                if not cleaned_pin:
                    raise ValueError("LAN PIN must be non-empty when provided")
                self._pin: str | None = cleaned_pin
            else:
                self._pin = f"{secrets.randbelow(1_000_000):06d}"

            if signing_key is not None:
                if len(signing_key) < 16:
                    raise ValueError("signing_key must be at least 16 bytes")
                self._signing_key: bytes | None = signing_key
            else:
                self._signing_key = secrets.token_bytes(32)
        else:
            self._pin = None
            self._signing_key = None

    @property
    def pin(self) -> str | None:
        """Ephemeral 6-digit PIN for CLI terminal output ONLY; never expose over HTTP."""
        return self._pin

    @property
    def lan_enabled(self) -> bool:
        return self._config.lan

    @property
    def lan_readonly(self) -> bool:
        return self._config.lan_readonly

    @property
    def cookie_name(self) -> str:
        return self._cookie_name

    @property
    def max_body_bytes(self) -> int:
        return self._max_body_bytes

    def _is_valid_same_origin(self, request: Request, host_hostname: str) -> bool:
        origin = request.headers.get("origin", "").strip()
        if not origin:
            return True
        if origin.lower() == "null":
            return False
        parsed = urlparse(origin)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return False
        origin_host = parsed.hostname.lower()
        normalized_host = host_hostname.strip("[]").lower()
        if origin_host == normalized_host:
            return True
        return not self._config.lan and origin_host in ALLOWED_LOCAL_HOSTS

    def _check_lan_flood(self, client_ip: str) -> int | None:
        """Enforce per-IP rolling 60s request budget for non-loopback LAN clients."""
        key = client_ip.strip() or "<unknown>"
        now = self._clock()
        cutoff = now - _LAN_FLOOD_WINDOW_SEC
        with self._lock:
            if len(self._lan_request_windows) > _MAX_TRACKED_IPS:
                stale_ips = [
                    ip
                    for ip, dq in self._lan_request_windows.items()
                    if not dq or dq[-1] <= cutoff
                ]
                for ip in stale_ips:
                    self._lan_request_windows.pop(ip, None)
                while len(self._lan_request_windows) > _MAX_TRACKED_IPS:
                    oldest_ip = next(iter(self._lan_request_windows))
                    self._lan_request_windows.pop(oldest_ip, None)

            window = self._lan_request_windows.get(key)
            if window is None:
                window = deque()
                self._lan_request_windows[key] = window
            while window and window[0] <= cutoff:
                window.popleft()
            if len(window) >= self._max_lan_rpm:
                retry_after = max(1, math.ceil((window[0] + _LAN_FLOOD_WINDOW_SEC) - now))
                return retry_after
            window.append(now)
            return None

    def extract_client_ip(self, request: Request) -> str:
        return extract_client_ip(request)

    def is_loopback_ip(self, client_ip: str) -> bool:
        return is_loopback_ip(client_ip)

    def is_loopback_request(self, request: Request) -> bool:
        return is_loopback_ip(extract_client_ip(request))

    def is_allowed_local_host(self, host_headers: list[str]) -> bool:
        if len(host_headers) != 1:
            return False
        hostname = extract_host_hostname(host_headers[0])
        return hostname is not None and hostname in ALLOWED_LOCAL_HOSTS

    def is_trusted_loopback_request(self, request: Request) -> bool:
        """Require BOTH a loopback peer IP and an allowed local Host header."""
        return self.is_loopback_request(request) and self.is_allowed_local_host(
            request.headers.getlist("host")
        )

    def issue_session_cookie(self) -> str:
        if self._signing_key is None:
            raise RuntimeError("Cannot issue LAN session cookie when LAN mode is disabled")
        nonce = secrets.token_hex(16)
        payload = f"v1.{nonce}"
        signature = hmac.new(
            self._signing_key,
            payload.encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        return f"{payload}.{signature}"

    def verify_session_cookie(self, token: str | None) -> bool:
        if self._signing_key is None or not token:
            return False
        parts = token.split(".")
        if len(parts) != 3:
            return False
        version, nonce, signature = parts
        if version != "v1" or len(nonce) != 32 or len(signature) != 64:
            return False
        try:
            bytes.fromhex(nonce)
            bytes.fromhex(signature)
        except ValueError:
            return False
        payload = f"{version}.{nonce}"
        expected = hmac.new(
            self._signing_key,
            payload.encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(signature, expected)

    def is_authenticated_request(self, request: Request) -> bool:
        if not self._config.lan:
            return self.is_trusted_loopback_request(request)
        if self.is_trusted_loopback_request(request):
            return True
        return self.verify_session_cookie(request.cookies.get(self._cookie_name))

    def _prune_attempts(self, now: float) -> None:
        if len(self._attempts) <= _MAX_TRACKED_IPS:
            return
        expired_keys = [
            ip
            for ip, rec in self._attempts.items()
            if rec.locked_until is not None and now >= rec.locked_until
        ]
        for ip in expired_keys:
            self._attempts.pop(ip, None)
        while len(self._attempts) > _MAX_TRACKED_IPS:
            oldest_ip = min(self._attempts, key=lambda ip: self._attempts[ip].last_seen)
            self._attempts.pop(oldest_ip, None)

    def verify_pin(self, client_ip: str, candidate_pin: str) -> tuple[bool, int | None]:
        """Verify candidate PIN in constant time with per-IP 5-failure 300s lockout."""
        if not self._config.lan or self._pin is None:
            return (False, None)

        key = client_ip.strip() or "<unknown>"
        now = self._clock()

        with self._lock:
            record = self._attempts.get(key)
            if record is not None and record.locked_until is not None:
                if now < record.locked_until:
                    remaining = max(1, math.ceil(record.locked_until - now))
                    return (False, remaining)
                record.failures = 0
                record.locked_until = None

            matched = hmac.compare_digest(
                candidate_pin.strip().encode("utf-8"),
                self._pin.encode("utf-8"),
            )
            if matched:
                self._attempts.pop(key, None)
                return (True, None)

            if record is None:
                record = _AttemptRecord()
                self._attempts[key] = record

            record.failures += 1
            record.last_seen = now
            if record.failures >= self._max_failures:
                record.locked_until = now + self._lockout_sec
                self._prune_attempts(now)
                return (False, max(1, math.ceil(self._lockout_sec)))

            self._prune_attempts(now)
            return (False, None)

    def check_request(self, request: Request) -> JSONResponse | None:
        """Evaluate Host-header, Origin CSRF, body size, loopback, LAN PIN, flood, and readonly."""
        host_headers = request.headers.getlist("host")
        host_hostname = (
            extract_host_hostname(host_headers[0]) if len(host_headers) == 1 else None
        )
        if host_hostname is None:
            detail = (
                LOCAL_HOST_FORBIDDEN_DETAIL if not self._config.lan else INVALID_HOST_DETAIL
            )
            return JSONResponse(status_code=403, content={"detail": detail})

        method = request.method.upper()
        if method in {"POST", "PUT", "PATCH", "DELETE"} and not self._is_valid_same_origin(
            request, host_hostname
        ):
            return JSONResponse(
                status_code=403,
                content={"detail": CROSS_ORIGIN_FORBIDDEN_DETAIL},
            )

        raw_cl = request.headers.get("content-length", "").strip()
        if raw_cl.isascii() and raw_cl.isdigit() and int(raw_cl) > self._max_body_bytes:
            return JSONResponse(
                status_code=413,
                content={"detail": PAYLOAD_TOO_LARGE_DETAIL},
            )

        if not self._config.lan:
            if not self.is_trusted_loopback_request(request):
                return JSONResponse(
                    status_code=403,
                    content={"detail": LOCAL_HOST_FORBIDDEN_DETAIL},
                )
            return None

        if self.is_trusted_loopback_request(request):
            return None

        path = request.url.path
        normalized_path = path.rstrip("/") or "/"

        if method in {"GET", "HEAD"} and _is_public_static_path(path):
            return None

        if normalized_path.startswith("/api/") or normalized_path.startswith("/_mock"):
            retry_after = self._check_lan_flood(extract_client_ip(request))
            if retry_after is not None:
                return JSONResponse(
                    status_code=429,
                    content={"detail": LAN_FLOOD_DETAIL},
                    headers={"Retry-After": str(retry_after)},
                )

        if normalized_path == "/api/lan-auth/status" and method in {"GET", "HEAD"}:
            return None

        if normalized_path == "/api/lan-auth" and method == "POST":
            return None

        if not self.verify_session_cookie(request.cookies.get(self._cookie_name)):
            return JSONResponse(
                status_code=401,
                content={"detail": LAN_AUTH_REQUIRED_DETAIL},
            )

        if self._config.lan_readonly:
            if normalized_path == "/_mock" or normalized_path.startswith("/_mock/"):
                return JSONResponse(
                    status_code=403,
                    content={"detail": LAN_READONLY_DETAIL},
                )
            if method not in {"GET", "HEAD", "OPTIONS"}:
                return JSONResponse(
                    status_code=403,
                    content={"detail": LAN_READONLY_DETAIL},
                )

        return None


class SecurityMiddleware:
    """Pure ASGI middleware enforcing security headers, body caps, DNS-rebinding & LAN guards."""

    def __init__(self, app: ASGIApp, guard: LanAuthGuard) -> None:
        self.app = app
        self._guard = guard

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def _send_with_security_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                raw_headers: list[tuple[bytes, bytes]] = list(message.get("headers", []))
                existing = {name.lower() for name, _ in raw_headers}
                for hdr_name, hdr_val in SECURITY_RESPONSE_HEADERS:
                    if hdr_name not in existing:
                        raw_headers.append((hdr_name, hdr_val))
                message = {**message, "headers": raw_headers}
            await send(message)

        request = Request(scope)
        rejection = self._guard.check_request(request)
        if rejection is not None:
            await rejection(scope, receive, _send_with_security_headers)
            return

        method = str(scope.get("method", "GET")).upper()
        if method not in {"POST", "PUT", "PATCH", "DELETE"}:
            await self.app(scope, receive, _send_with_security_headers)
            return

        # Enforce hard 64 KiB body cap upfront for both Content-Length and chunked streams.
        max_bytes = self._guard.max_body_bytes
        chunks: list[bytes] = []
        bytes_received = 0
        disconnected = False

        while True:
            msg = await receive()
            msg_type = msg.get("type")
            if msg_type == "http.disconnect":
                disconnected = True
                break
            if msg_type != "http.request":
                continue
            body_chunk = msg.get("body", b"")
            if isinstance(body_chunk, (bytes, bytearray)) and body_chunk:
                bytes_received += len(body_chunk)
                if bytes_received > max_bytes:
                    too_large = JSONResponse(
                        status_code=413,
                        content={"detail": PAYLOAD_TOO_LARGE_DETAIL},
                    )
                    await too_large(scope, receive, _send_with_security_headers)
                    return
                chunks.append(bytes(body_chunk))
            if not msg.get("more_body", False):
                break

        buffered_body = b"".join(chunks)
        body_replayed = False

        async def _replay_receive() -> Message:
            nonlocal body_replayed
            if not body_replayed:
                body_replayed = True
                if disconnected:
                    return {"type": "http.disconnect"}
                return {
                    "type": "http.request",
                    "body": buffered_body,
                    "more_body": False,
                }
            return await receive()

        await self.app(scope, _replay_receive, _send_with_security_headers)


__all__ = [
    "ALLOWED_LOCAL_HOSTS",
    "CROSS_ORIGIN_FORBIDDEN_DETAIL",
    "INVALID_HOST_DETAIL",
    "LAN_AUTH_REQUIRED_DETAIL",
    "LAN_FLOOD_DETAIL",
    "LAN_READONLY_DETAIL",
    "LAN_SESSION_COOKIE_NAME",
    "LOCAL_HOST_FORBIDDEN_DETAIL",
    "LOOPBACK_CLIENT_NAMES",
    "LanAuthGuard",
    "MAX_LAN_API_REQUESTS_PER_MINUTE",
    "MAX_PIN_FAILURES",
    "MAX_REQUEST_BODY_BYTES",
    "PAYLOAD_TOO_LARGE_DETAIL",
    "PIN_LOCKOUT_SECONDS",
    "SECURITY_RESPONSE_HEADERS",
    "SecurityMiddleware",
    "extract_client_ip",
    "extract_host_hostname",
    "is_loopback_ip",
]
