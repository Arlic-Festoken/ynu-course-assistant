"""YNU undergraduate course-selection wire protocol client and domain models."""

from __future__ import annotations

from ynu_course_assistant.protocol.client import (
    AUTH_EXPIRED_KEYWORDS,
    MAX_CAPTCHA_BYTES,
    MAX_RESPONSE_BYTES,
    MAX_RETRY_AFTER_SEC,
    AuthExpiredSignal,
    RateLimitSignal,
    UpstreamHttpError,
    YnuApiClient,
    YnuProtocolError,
    parse_retry_after,
)
from ynu_course_assistant.protocol.endpoints import (
    DEFAULT_BASE_URL,
    XSXK_PATH_PREFIX,
    extract_origin,
    normalize_base_url,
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
)

__all__ = [
    "AUTH_EXPIRED_KEYWORDS",
    "AuthContext",
    "AuthExpiredSignal",
    "BatchInfo",
    "CaptchaPayload",
    "CourseClass",
    "CourseSearchPage",
    "CourseType",
    "DEFAULT_BASE_URL",
    "LoginSuccess",
    "MAX_CAPTCHA_BYTES",
    "MAX_RESPONSE_BYTES",
    "MAX_RETRY_AFTER_SEC",
    "RateLimitSignal",
    "RawApiOutcome",
    "SelectedCourse",
    "StudentProfile",
    "TimetableEntry",
    "TimetableSnapshot",
    "UpstreamHttpError",
    "XSXK_PATH_PREFIX",
    "YnuApiClient",
    "YnuProtocolError",
    "extract_origin",
    "normalize_base_url",
    "parse_retry_after",
    "parse_bool_field",
    "parse_int_field",
]
