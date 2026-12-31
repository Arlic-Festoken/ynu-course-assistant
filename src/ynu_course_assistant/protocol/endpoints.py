from __future__ import annotations

import json
from collections.abc import Mapping
from urllib.parse import quote, urlparse

from ynu_course_assistant.protocol.models import AuthContext, CourseType

XSXK_PATH_PREFIX = "/xsxkapp/sys/xsxkapp"
DEFAULT_ORIGIN = "https://xk.ynu.edu.cn"
DEFAULT_BASE_URL = f"{DEFAULT_ORIGIN}{XSXK_PATH_PREFIX}"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

ACCEPT_JSON = "application/json, text/javascript, */*; q=0.01"
ACCEPT_IMAGE = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"

INDEX_PATH = "*default/index.do"
GRABLESSONS_PATH = "*default/grablessons.do"
VCODE_TOKEN_PATH = "student/4/vcode.do"
VCODE_IMAGE_PATH = "student/vcode/image.do"
LOGIN_CHECK_PATH = "student/check/login.do"
BATCH_CONFIRM_PATH = "student/xklcqr.do"
BATCH_LIST_PATH = "elective/batch.do"
VOLUNTEER_PATH = "elective/volunteer.do"
COURSE_RESULT_PATH = "elective/courseResult.do"
TEACHING_TIME_PATH = "elective/teachingTime.do"
NO_ARRANGED_PATH = "elective/noArranged.do"


def normalize_base_url(base_url: str) -> str:
    """Normalize a host/origin or full XSXK base URL into the canonical API base URL."""
    cleaned = base_url.strip().rstrip("/")
    if not cleaned:
        return DEFAULT_BASE_URL
    if cleaned.endswith(XSXK_PATH_PREFIX):
        return cleaned
    return f"{cleaned}{XSXK_PATH_PREFIX}"


def extract_origin(base_url: str) -> str:
    """Extract scheme://netloc origin from a base URL."""
    parsed = urlparse(base_url)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return DEFAULT_ORIGIN


def build_url(base_url: str, relative_path: str) -> str:
    """Join canonical XSXK base URL with a relative endpoint path (never attaching ?token=)."""
    return f"{normalize_base_url(base_url)}/{relative_path.lstrip('/')}"


def student_profile_path(student_code: str) -> str:
    """Build relative path for GET /student/{student_code}.do."""
    cleaned = quote(student_code.strip(), safe="")
    if not cleaned:
        raise ValueError("student_code must be non-empty")
    return f"student/{cleaned}.do"


def course_query_path(course_type: CourseType) -> str:
    """Build relative path for POST /elective/{endpoint}."""
    return f"elective/{course_type.endpoint}"


def format_cookie_header(cookies: Mapping[str, str]) -> str:
    """Format explicit cookie key/value pairs for the HTTP Cookie header."""
    return "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v)


def build_auth_cookies(creds: AuthContext) -> dict[str, str]:
    """Return explicit per-request auth cookies bound to the given AuthContext."""
    return {
        "_WEU": creds.cookie_weu,
        "JSESSIONID": creds.cookie_jsessionid,
    }


def build_prelogin_headers(
    base_url: str,
    cookies: Mapping[str, str] | None = None,
    *,
    accept: str = ACCEPT_JSON,
    xhr: bool = False,
) -> dict[str, str]:
    """Build HTTP headers for pre-login and unauthenticated /student/* requests."""
    norm_base = normalize_base_url(base_url)
    headers: dict[str, str] = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": accept,
        "Origin": extract_origin(norm_base),
        "Referer": f"{norm_base}/{INDEX_PATH}",
    }
    if xhr:
        headers["X-Requested-With"] = "XMLHttpRequest"
    if cookies:
        cookie_header = format_cookie_header(cookies)
        if cookie_header:
            headers["Cookie"] = cookie_header
    return headers


def build_student_headers(base_url: str, creds: AuthContext) -> dict[str, str]:
    """Build authenticated headers for /student/* endpoints (Referer: index.do)."""
    norm_base = normalize_base_url(base_url)
    headers: dict[str, str] = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": ACCEPT_JSON,
        "Origin": extract_origin(norm_base),
        "Referer": f"{norm_base}/{INDEX_PATH}",
        "X-Requested-With": "XMLHttpRequest",
        "token": creds.token,
    }
    cookie_header = format_cookie_header(build_auth_cookies(creds))
    if cookie_header:
        headers["Cookie"] = cookie_header
    return headers


def build_elective_headers(base_url: str, creds: AuthContext) -> dict[str, str]:
    """Build authenticated headers for /elective/* endpoints (Referer: grablessons.do?token=...)."""
    norm_base = normalize_base_url(base_url)
    headers: dict[str, str] = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": ACCEPT_JSON,
        "Origin": extract_origin(norm_base),
        "Referer": f"{norm_base}/{GRABLESSONS_PATH}?token={creds.token}",
        "X-Requested-With": "XMLHttpRequest",
        "token": creds.token,
    }
    cookie_header = format_cookie_header(build_auth_cookies(creds))
    if cookie_header:
        headers["Cookie"] = cookie_header
    return headers


def build_login_params(
    *,
    timestamp_ms: int,
    student_code: str,
    password: str,
    verify_code: str,
    vtoken: str,
) -> dict[str, str]:
    """Serialize query params for GET /student/check/login.do ('timestrap' sic!)."""
    return {
        "timestrap": str(timestamp_ms),
        "loginName": student_code,
        "loginPwd": password,
        "verifyCode": verify_code,
        "vtoken": vtoken,
    }


def build_query_setting_form(
    *,
    student_code: str,
    campus: str,
    batch_code: str,
    course_type: CourseType,
    query_content: str,
    page_number: int = 0,
    page_size: int = 50,
) -> dict[str, str]:
    """Serialize single-encoded querySetting form field for course queries."""
    payload = {
        "data": {
            "studentCode": student_code,
            "campus": campus,
            "electiveBatchCode": batch_code,
            "isMajor": "1",
            "teachingClassType": course_type.code,
            "checkConflict": "2",
            "checkCapacity": "2",
            "queryContent": query_content,
        },
        "pageSize": str(page_size),
        "pageNumber": str(page_number),
        "order": "",
    }
    return {"querySetting": json.dumps(payload, ensure_ascii=False)}


def build_volunteer_form(
    *,
    student_code: str,
    campus: str,
    batch_code: str,
    teaching_class_id: str,
    course_type: CourseType,
) -> dict[str, str]:
    """Serialize single-encoded addParam form field for POST /elective/volunteer.do.

    Note: YNU requires lowercase 'd' in 'teachingClassId' and exactly 7 fields.
    """
    payload = {
        "data": {
            "operationType": "1",
            "studentCode": student_code,
            "electiveBatchCode": batch_code,
            "teachingClassId": teaching_class_id,
            "teachingClassType": course_type.code,
            "isMajor": "1",
            "campus": campus,
        }
    }
    return {"addParam": json.dumps(payload, ensure_ascii=False)}


__all__ = [
    "ACCEPT_IMAGE",
    "ACCEPT_JSON",
    "BATCH_CONFIRM_PATH",
    "BATCH_LIST_PATH",
    "COURSE_RESULT_PATH",
    "CourseType",
    "DEFAULT_BASE_URL",
    "DEFAULT_ORIGIN",
    "DEFAULT_USER_AGENT",
    "GRABLESSONS_PATH",
    "INDEX_PATH",
    "LOGIN_CHECK_PATH",
    "NO_ARRANGED_PATH",
    "TEACHING_TIME_PATH",
    "VCODE_IMAGE_PATH",
    "VCODE_TOKEN_PATH",
    "VOLUNTEER_PATH",
    "XSXK_PATH_PREFIX",
    "build_auth_cookies",
    "build_elective_headers",
    "build_login_params",
    "build_prelogin_headers",
    "build_query_setting_form",
    "build_student_headers",
    "build_url",
    "build_volunteer_form",
    "course_query_path",
    "extract_origin",
    "format_cookie_header",
    "normalize_base_url",
    "student_profile_path",
]
