"""FastAPI web backend, loopback/LAN security guards, and runtime wiring."""

from __future__ import annotations

from ynu_course_assistant.web.app import MAX_ACTIVE_WATCH_ITEMS, AppRuntime, create_app
from ynu_course_assistant.web.security import (
    ALLOWED_LOCAL_HOSTS,
    LAN_SESSION_COOKIE_NAME,
    LOOPBACK_CLIENT_NAMES,
    MAX_LAN_API_REQUESTS_PER_MINUTE,
    MAX_REQUEST_BODY_BYTES,
    SECURITY_RESPONSE_HEADERS,
    LanAuthGuard,
    SecurityMiddleware,
    extract_client_ip,
    extract_host_hostname,
    is_loopback_ip,
)

__all__ = [
    "ALLOWED_LOCAL_HOSTS",
    "AppRuntime",
    "LAN_SESSION_COOKIE_NAME",
    "LOOPBACK_CLIENT_NAMES",
    "MAX_ACTIVE_WATCH_ITEMS",
    "MAX_LAN_API_REQUESTS_PER_MINUTE",
    "MAX_REQUEST_BODY_BYTES",
    "SECURITY_RESPONSE_HEADERS",
    "LanAuthGuard",
    "SecurityMiddleware",
    "create_app",
    "extract_client_ip",
    "extract_host_hostname",
    "is_loopback_ip",
]
