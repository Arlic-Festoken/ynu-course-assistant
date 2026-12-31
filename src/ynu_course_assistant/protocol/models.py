from __future__ import annotations

import math
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


def parse_bool_field(value: Any) -> bool:
    """Parse boolean flags leniently from YNU wire fields ('1', 1, True, 'true', etc.)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return math.isfinite(value) and value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "是"}
    return False


def try_parse_int(value: Any) -> int | None:
    """Parse an integer strictly enough to detect malformed upstream seat counts."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer():
            return int(value)
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            return int(cleaned)
        except ValueError:
            return None
    return None


def parse_int_field(value: Any, default: int = 0) -> int:
    """Parse an integer safely, returning default if value is missing or malformed."""
    parsed = try_parse_int(value)
    return parsed if parsed is not None else default


class CourseType(Enum):
    """Single source of truth for YNU undergraduate course categories."""

    RECOMMEND = ("recommend", "推荐课程", "TJKC", "recommendedCourse.do", True)
    MAJOR = ("major", "主修课程", "FANKC", "programCourse.do", True)
    CROSS_MAJOR = ("cross_major", "跨专业课程", "FAWKC", "programCourse.do", True)
    PUBLIC = ("public", "通识教育选修（素选）", "XGXK", "publicCourse.do", False)
    SPORT = ("sport", "体育课程", "TYKC", "programCourse.do", True)

    key: str
    label: str
    code: str
    endpoint: str
    nested_response: bool

    def __new__(
        cls,
        key: str,
        label: str,
        code: str,
        endpoint: str,
        nested_response: bool,
    ) -> CourseType:
        obj = object.__new__(cls)
        obj._value_ = key
        obj.key = key
        obj.label = label
        obj.code = code
        obj.endpoint = endpoint
        obj.nested_response = nested_response
        return obj

    @classmethod
    def from_any(cls, value: str | CourseType) -> CourseType:
        """Resolve a CourseType by internal key, YNU code, Chinese label, or member name."""
        if isinstance(value, CourseType):
            return value
        raw = value.strip()
        if not raw:
            raise ValueError("Unknown course type: ''")
        lowered = raw.lower()
        normalized = lowered.replace("-", "_").replace(" ", "_")

        if raw in {"通识教育选修", "素选", "通识选修"}:
            return cls.PUBLIC

        for member in cls:
            if raw == member.label:
                return member
            if lowered in {
                member.key.lower(),
                member.code.lower(),
                member.name.lower(),
                member.label.lower(),
            }:
                return member
            if normalized in {member.key.lower(), member.name.lower()}:
                return member
        raise ValueError(f"Unknown course type: {value!r}")


class AuthContext(BaseModel):
    """Per-session credentials bound to a monotonic session generation."""

    generation: int
    token: str = Field(repr=False)
    cookie_weu: str = Field(repr=False)
    cookie_jsessionid: str = Field(repr=False)


class BatchInfo(BaseModel):
    """YNU course selection round / batch metadata."""

    code: str
    name: str
    begin_time: str = ""
    end_time: str = ""
    is_open: bool = False
    type_name: str = ""


class StudentProfile(BaseModel):
    """Student campus & active batch metadata returned after login."""

    student_code: str
    campus: str = "02"
    campus_name: str = "呈贡校区"
    batch_code: str = ""
    batch_name: str = ""


class CourseClass(BaseModel):
    """Normalized teaching class record from any of the 5 YNU course categories."""

    teaching_class_id: str
    course_number: str = ""
    course_name: str
    teacher_name: str = ""
    course_type_code: str
    capacity: int = 0
    selected_count: int = 0
    remain: int = 0
    is_full: bool = False
    is_conflict: bool = False
    conflict_desc: str = ""
    teaching_place: str = ""
    credit: str = ""
    batch_code: str = ""


class CourseSearchPage(BaseModel):
    """Single page of YNU course search results."""

    items: list[CourseClass]
    total_count: int
    page_number: int
    page_size: int
    raw_row_count: int | None = None


class SelectedCourse(BaseModel):
    """Authoritative enrolled teaching class from courseResult.do."""

    teaching_class_id: str
    course_name: str
    teacher_name: str = ""
    teaching_place: str = ""
    credit: str = ""
    course_type_name: str = ""
    campus_name: str = ""
    is_conflict: bool = False
    conflict_desc: str = ""


class TimetableEntry(BaseModel):
    """Read-only arranged weekly timetable slot from teachingTime.do."""

    day_of_week: int
    begin_section: int
    end_section: int
    course_name: str
    teacher_name: str = ""
    teaching_place: str = ""
    weeks: str = ""


class TimetableSnapshot(BaseModel):
    """Combined read-only arranged and unarranged timetable snapshot."""

    arranged: list[TimetableEntry]
    unarranged: list[dict[str, str]]


class CaptchaPayload(BaseModel):
    """Raw CAPTCHA challenge payload returned before login."""

    vtoken: str
    image_bytes: bytes = Field(repr=False)
    cookies: dict[str, str] = Field(repr=False)


class LoginSuccess(BaseModel):
    """Credentials returned upon successful manual CAPTCHA login."""

    token: str = Field(repr=False)
    cookie_weu: str = Field(repr=False)
    cookie_jsessionid: str = Field(repr=False)


class RawApiOutcome(BaseModel):
    """Sanitized low-level outcome wrapper for authenticated upstream responses."""

    http_status: int
    generation: int
    json_body: dict[str, Any] | None = None
    text_snippet: str = ""
    is_redirect: bool = False
    redirect_location: str = ""


__all__ = [
    "AuthContext",
    "BatchInfo",
    "CaptchaPayload",
    "CourseClass",
    "CourseSearchPage",
    "CourseType",
    "LoginSuccess",
    "RawApiOutcome",
    "SelectedCourse",
    "StudentProfile",
    "TimetableEntry",
    "TimetableSnapshot",
    "parse_bool_field",
    "parse_int_field",
    "try_parse_int",
]
