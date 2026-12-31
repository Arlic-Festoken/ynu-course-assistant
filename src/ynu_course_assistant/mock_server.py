from __future__ import annotations

import json
import secrets
import struct
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from email.utils import formatdate
from typing import Any, Literal
from urllib.parse import parse_qs

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from ynu_course_assistant.protocol.endpoints import XSXK_PATH_PREFIX

VALID_MOCK_CAPTCHA = "1234"

# Minimal 5x7 pixel font for rendering "1234" cleanly in the stdlib PNG CAPTCHA.
_DIGIT_BITMAPS: dict[str, tuple[str, ...]] = {
    "1": (
        "..#..",
        ".##..",
        "..#..",
        "..#..",
        "..#..",
        "..#..",
        ".###.",
    ),
    "2": (
        ".###.",
        "#...#",
        "....#",
        "..##.",
        ".#...",
        "#....",
        "#####",
    ),
    "3": (
        ".###.",
        "#...#",
        "....#",
        "..##.",
        "....#",
        "#...#",
        ".###.",
    ),
    "4": (
        "...#.",
        "..##.",
        ".#.#.",
        "#..#.",
        "#####",
        "...#.",
        "...#.",
    ),
}


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _generate_captcha_png(code: str = VALID_MOCK_CAPTCHA) -> bytes:
    """Generate a genuine valid RGB PNG displaying the mock CAPTCHA digits (stdlib only)."""
    scale = 3
    margin_x = 12
    margin_y = 8
    char_w = 5 * scale
    char_h = 7 * scale
    spacing = 6

    width = margin_x * 2 + len(code) * char_w + max(0, len(code) - 1) * spacing
    height = margin_y * 2 + char_h

    bg = (242, 246, 252)
    fg = (25, 65, 145)
    grid = (218, 226, 238)

    pixels = bytearray()
    for y in range(height):
        pixels.append(0)  # PNG filter type 0 (None)
        for x in range(width):
            color = grid if (x % 12 == 0 or y % 12 == 0) else bg
            # Check if (x, y) falls on a glyph pixel
            rel_y = y - margin_y
            if 0 <= rel_y < char_h:
                glyph_row = rel_y // scale
                for idx, ch in enumerate(code):
                    gx0 = margin_x + idx * (char_w + spacing)
                    if gx0 <= x < gx0 + char_w:
                        glyph_col = (x - gx0) // scale
                        bitmap = _DIGIT_BITMAPS.get(ch)
                        if bitmap is not None and bitmap[glyph_row][glyph_col] == "#":
                            color = fg
                        break
            pixels.extend(color)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    compressed = zlib.compress(bytes(pixels), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


MOCK_CAPTCHA_PNG: bytes = _generate_captcha_png(VALID_MOCK_CAPTCHA)


@dataclass
class MockBatchRecord:
    code: str
    name: str
    begin_time: str
    end_time: str
    current_time: str
    is_open: bool
    type_name: str = "选课"


@dataclass
class MockCourseRecord:
    teaching_class_id: str
    course_number: str
    course_name: str
    teacher_name: str
    course_type_code: str
    course_type_name: str
    capacity: int
    selected_count: int
    is_full: bool = False
    is_conflict: bool = False
    conflict_desc: str = ""
    teaching_place: str = "呈贡校区 格物楼2101"
    credit: str = "2.0"
    campus: str = "02"
    campus_name: str = "呈贡校区"


@dataclass
class MockSessionRecord:
    token: str
    cookie_weu: str
    cookie_jsessionid: str
    student_code: str


class MockYnuState:
    """Mutable in-memory state backing the local simulated YNU course-selection server."""

    def __init__(self) -> None:
        self.batches: list[MockBatchRecord] = [
            MockBatchRecord(
                code="2026-2027-1-ROUND1",
                name="2026秋季第一轮选课（已结束）",
                begin_time="2026-08-20 09:00:00",
                end_time="2026-08-25 17:00:00",
                current_time="2026-09-02 10:00:00",
                is_open=False,
                type_name="正选",
            ),
            MockBatchRecord(
                code="2026-2027-1-ROUND2",
                name="2026秋季第二轮补退选",
                begin_time="2026-09-01 09:00:00",
                end_time="2026-09-10 17:00:00",
                current_time="2026-09-02 10:00:00",
                is_open=True,
                type_name="补退选",
            ),
        ]
        self.active_batch_code: str = "2026-2027-1-ROUND2"
        self.active_batch_name: str = "2026秋季第二轮补退选"

        self.courses: dict[str, MockCourseRecord] = {
            c.teaching_class_id: c
            for c in [
                # TJKC (RECOMMEND, nested tcList)
                MockCourseRecord(
                    teaching_class_id="TC_TJKC_001",
                    course_number="CS101",
                    course_name="数据结构与算法",
                    teacher_name="张伟",
                    course_type_code="TJKC",
                    course_type_name="推荐课程",
                    capacity=60,
                    selected_count=60,
                    is_full=True,
                    teaching_place="呈贡校区 格物楼2101 周一3-4节",
                    credit="4.0",
                ),
                MockCourseRecord(
                    teaching_class_id="TC_TJKC_002",
                    course_number="CS101",
                    course_name="数据结构与算法",
                    teacher_name="李娜",
                    course_type_code="TJKC",
                    course_type_name="推荐课程",
                    capacity=60,
                    selected_count=58,
                    is_full=False,
                    is_conflict=True,
                    conflict_desc="与《大学英语》周一3-4节时间冲突",
                    teaching_place="呈贡校区 格物楼2102 周一3-4节",
                    credit="4.0",
                ),
                MockCourseRecord(
                    teaching_class_id="TC_TJKC_FULL_FLAG",
                    course_number="CS205",
                    course_name="操作系统原理",
                    teacher_name="王强",
                    course_type_code="TJKC",
                    course_type_name="推荐课程",
                    capacity=40,
                    selected_count=38,
                    is_full=True,  # Explicitly tests isFull="1" -> remain == 0 defense
                    teaching_place="呈贡校区 楠苑综合楼305 周三1-2节",
                    credit="3.5",
                ),
                # FANKC (MAJOR, nested tcList)
                MockCourseRecord(
                    teaching_class_id="TC_FANKC_001",
                    course_number="SE301",
                    course_name="软件工程导论",
                    teacher_name="赵敏",
                    course_type_code="FANKC",
                    course_type_name="主修课程",
                    capacity=50,
                    selected_count=50,
                    is_full=True,
                    teaching_place="呈贡校区 力行楼1104 周二5-6节",
                    credit="3.0",
                ),
                MockCourseRecord(
                    teaching_class_id="TC_FANKC_002",
                    course_number="SE301",
                    course_name="软件工程导论",
                    teacher_name="钱学",
                    course_type_code="FANKC",
                    course_type_name="主修课程",
                    capacity=50,
                    selected_count=47,
                    is_full=False,
                    teaching_place="呈贡校区 力行楼1105 周四5-6节",
                    credit="3.0",
                ),
                # FAWKC (CROSS_MAJOR, nested tcList)
                MockCourseRecord(
                    teaching_class_id="TC_FAWKC_001",
                    course_number="ECON201",
                    course_name="微观经济学",
                    teacher_name="孙悦",
                    course_type_code="FAWKC",
                    course_type_name="跨专业课程",
                    capacity=45,
                    selected_count=44,
                    is_full=False,
                    teaching_place="呈贡校区 明远楼203 周五1-2节",
                    credit="2.0",
                ),
                # XGXK (PUBLIC, flat list)
                MockCourseRecord(
                    teaching_class_id="TC_XGXK_001",
                    course_number="GE101",
                    course_name="云南民族文化赏析",
                    teacher_name="周琳",
                    course_type_code="XGXK",
                    course_type_name="通识教育选修（素选）",
                    capacity=80,
                    selected_count=80,
                    is_full=True,
                    teaching_place="呈贡校区 文汇楼1201 周三9-10节",
                    credit="2.0",
                ),
                MockCourseRecord(
                    teaching_class_id="TC_XGXK_002",
                    course_number="GE102",
                    course_name="人工智能通识",
                    teacher_name="吴刚",
                    course_type_code="XGXK",
                    course_type_name="通识教育选修（素选）",
                    capacity=100,
                    selected_count=95,
                    is_full=False,
                    is_conflict=True,
                    conflict_desc="与《高等数学（上）》周一1-2节时间冲突",
                    teaching_place="呈贡校区 文汇楼1302 周一1-2节",
                    credit="2.0",
                ),
                # TYKC (SPORT, nested tcList)
                MockCourseRecord(
                    teaching_class_id="TC_TYKC_001",
                    course_number="PE105",
                    course_name="羽毛球（提高班）",
                    teacher_name="郑健",
                    course_type_code="TYKC",
                    course_type_name="体育课程",
                    capacity=30,
                    selected_count=30,
                    is_full=True,
                    teaching_place="呈贡校区 体育馆B场 周四7-8节",
                    credit="1.0",
                ),
                MockCourseRecord(
                    teaching_class_id="TC_TYKC_002",
                    course_number="PE106",
                    course_name="网球（初级）",
                    teacher_name="冯涛",
                    course_type_code="TYKC",
                    course_type_name="体育课程",
                    capacity=30,
                    selected_count=28,
                    is_full=False,
                    teaching_place="呈贡校区 网球场3号 周二7-8节",
                    credit="1.0",
                ),
            ]
        }

        self.selected_courses: list[dict[str, Any]] = [
            {
                "teachingClassID": "TC_SELECTED_001",
                "courseName": "高等数学（上）",
                "teacherName": "陈明",
                "teachingPlace": "呈贡校区 格物楼1101 周一1-2节",
                "credit": "5.0",
                "courseTypeName": "必修课程",
                "campusName": "呈贡校区",
                "isConflict": "0",
                "conflictDesc": "",
            }
        ]
        self.arranged_timetable: list[dict[str, Any]] = [
            {
                "dayOfWeek": 1,
                "beginSection": 1,
                "endSection": 2,
                "courseName": "高等数学（上）",
                "teacherName": "陈明",
                "teachingPlace": "格物楼1101",
                "weekName": "1-16周",
            },
            {
                "dayOfWeek": 3,
                "beginSection": 3,
                "endSection": 4,
                "courseName": "大学英语",
                "teacherName": "林芳",
                "teachingPlace": "文汇楼2105",
                "weekName": "1-16周",
            },
        ]
        self.unarranged_timetable: list[dict[str, str]] = [
            {
                "courseName": "大学生创新创业实践",
                "teacherName": "教务处指导组",
                "credit": "1.0",
                "remark": "分散安排，不占固定课表节次",
            }
        ]

        self.valid_vtokens: dict[str, None] = {}
        self.active_sessions: dict[str, MockSessionRecord] = {}
        self.confirmed_batches: set[tuple[str, str]] = set()
        self.ghost_seat_ids: set[str] = set()
        self.next_select_errors: dict[str, str] = {}
        self.rate_limit_remaining: int = 0
        self.server_error_remaining: int = 0
        self.server_error_mode: Literal["503", "502_html", "200_html"] = "503"
        self.portal_closed_status: int | None = None
        self.recorded_requests: list[dict[str, Any]] = []

    def release_seat(self, tc_id: str, seats: int = 1) -> bool:
        """Open at least `seats` free seats on the target teaching class."""
        course = self.courses.get(tc_id)
        if course is None:
            return False
        delta = max(1, seats)
        new_selected = max(0, course.selected_count - delta)
        if course.capacity - new_selected < delta:
            course.capacity = new_selected + delta
        course.selected_count = new_selected
        course.is_full = False
        return True

    def set_ghost_seat(self, tc_id: str, enabled: bool = True) -> bool:
        """Toggle ghost-seat simulation (volunteer.do succeeds, courseResult.do excludes it)."""
        course = self.courses.get(tc_id)
        if course is None:
            return False
        if enabled:
            self.ghost_seat_ids.add(tc_id)
            course.is_full = False
            if course.capacity <= course.selected_count:
                if course.selected_count > 0:
                    course.selected_count -= 1
                else:
                    course.capacity = 1
        else:
            self.ghost_seat_ids.discard(tc_id)
        return True

    def expire_current_session(self) -> None:
        """Invalidate all currently active mock sessions."""
        self.active_sessions.clear()

    def set_rate_limit_responses(self, count: int) -> None:
        """Force the next `count` authenticated requests to return WAF HTTP 403."""
        self.rate_limit_remaining = max(0, count)

    def set_server_error_responses(
        self,
        count: int,
        mode: Literal["503", "502_html", "200_html"] = "503",
    ) -> None:
        """Force the next `count` authenticated requests to simulate a portal crash."""
        self.server_error_remaining = max(0, count)
        self.server_error_mode = mode

    def set_portal_closed(self, closed: bool, status_code: int = 503) -> None:
        """Toggle portal maintenance/closed status on index.do for preflight auto-watch tests."""
        self.portal_closed_status = status_code if closed else None

    def set_active_batch_window(
        self,
        *,
        opens_in_sec: float | None = None,
        is_open: bool | None = None,
    ) -> MockBatchRecord | None:
        """Adjust active batch begin_time relative to current Asia/Shanghai clock."""
        target = next((b for b in self.batches if b.code == self.active_batch_code), None)
        if target is None:
            return None
        shanghai = timezone(timedelta(hours=8))
        now_cn = datetime.now(UTC).astimezone(shanghai)
        if opens_in_sec is not None:
            begin_dt = now_cn + timedelta(seconds=opens_in_sec)
            end_dt = begin_dt + timedelta(hours=4)
            target.begin_time = begin_dt.strftime("%Y-%m-%d %H:%M:%S")
            target.end_time = end_dt.strftime("%Y-%m-%d %H:%M:%S")
            target.current_time = now_cn.strftime("%Y-%m-%d %H:%M:%S")
            target.is_open = opens_in_sec <= 0.0 if is_open is None else is_open
        elif is_open is not None:
            target.is_open = is_open
        return target

    def set_next_select_error(self, tc_id: str, msg: str) -> None:
        """Configure a one-shot business rejection message on volunteer.do for `tc_id`."""
        cleaned = msg.strip()
        if cleaned:
            self.next_select_errors[tc_id] = cleaned
        else:
            self.next_select_errors.pop(tc_id, None)

    def switch_active_batch(self, new_code: str, new_name: str) -> None:
        """Close previous batches and switch the active open batch."""
        now_time = "2026-09-12 10:00:00"
        for batch in self.batches:
            batch.is_open = False
            batch.current_time = now_time
            if batch.end_time >= now_time:
                batch.end_time = "2026-09-11 17:00:00"
        existing = next((b for b in self.batches if b.code == new_code), None)
        if existing is not None:
            existing.name = new_name
            existing.begin_time = "2026-09-12 09:00:00"
            existing.end_time = "2026-09-20 17:00:00"
            existing.current_time = now_time
            existing.is_open = True
        else:
            self.batches.append(
                MockBatchRecord(
                    code=new_code,
                    name=new_name,
                    begin_time="2026-09-12 09:00:00",
                    end_time="2026-09-20 17:00:00",
                    current_time=now_time,
                    is_open=True,
                    type_name="补退选",
                )
            )
        self.active_batch_code = new_code
        self.active_batch_name = new_name

    def summary(self) -> dict[str, Any]:
        """Return a safe, secret-free JSON summary of mock server state."""
        return {
            "active_batch_code": self.active_batch_code,
            "active_batch_name": self.active_batch_name,
            "active_session_count": len(self.active_sessions),
            "rate_limit_remaining": self.rate_limit_remaining,
            "server_error_remaining": self.server_error_remaining,
            "server_error_mode": self.server_error_mode,
            "portal_closed_status": self.portal_closed_status,
            "ghost_seat_ids": sorted(self.ghost_seat_ids),
            "next_select_errors": dict(self.next_select_errors),
            "confirmed_batches": [
                {"batch_code": b, "student_code": s} for b, s in sorted(self.confirmed_batches)
            ],
            "selected_teaching_class_ids": [
                str(item["teachingClassID"]) for item in self.selected_courses
            ],
            "batches": [
                {
                    "code": b.code,
                    "name": b.name,
                    "is_open": b.is_open,
                    "type_name": b.type_name,
                }
                for b in self.batches
            ],
            "courses": [
                {
                    "teaching_class_id": c.teaching_class_id,
                    "course_number": c.course_number,
                    "course_name": c.course_name,
                    "course_type_code": c.course_type_code,
                    "capacity": c.capacity,
                    "selected_count": c.selected_count,
                    "remain": 0 if c.is_full else max(0, c.capacity - c.selected_count),
                    "is_full": c.is_full,
                    "is_ghost": c.teaching_class_id in self.ghost_seat_ids,
                    "is_conflict": c.is_conflict,
                    "conflict_desc": c.conflict_desc,
                }
                for c in self.courses.values()
            ],
        }


class ReleaseSeatRequest(BaseModel):
    teaching_class_id: str
    seats: int = Field(default=1, ge=1)


class GhostSeatRequest(BaseModel):
    teaching_class_id: str
    enabled: bool = True


class RateLimitRequest(BaseModel):
    count: int = Field(default=3, ge=0)


class SwitchBatchRequest(BaseModel):
    batch_code: str
    batch_name: str


class SelectErrorRequest(BaseModel):
    teaching_class_id: str
    msg: str


class ServerErrorRequest(BaseModel):
    count: int = Field(default=3, ge=0, le=50)
    mode: Literal["503", "502_html", "200_html"] = "503"


class PortalStatusRequest(BaseModel):
    open: bool = True
    status_code: int = Field(default=503, ge=400, le=599)


class BatchWindowRequest(BaseModel):
    opens_in_sec: float | None = Field(default=10.0, ge=-3600.0, le=86400.0)
    is_open: bool | None = None


def create_mock_admin_router(
    state_or_getter: MockYnuState | Callable[[], MockYnuState | None],
) -> APIRouter:
    """Create standardized /_mock/* admin control routes for mock & live dev UI."""
    router = APIRouter(prefix="/_mock", tags=["mock-admin"])

    def _require_state() -> MockYnuState:
        resolved = state_or_getter() if callable(state_or_getter) else state_or_getter
        if resolved is None:
            raise HTTPException(status_code=404, detail="Not Found")
        return resolved

    @router.post("/release-seat")
    async def mock_release_seat(body: ReleaseSeatRequest) -> dict[str, Any]:
        cur = _require_state()
        if not cur.release_seat(body.teaching_class_id, seats=body.seats):
            raise HTTPException(status_code=404, detail="Unknown teaching_class_id")
        return {
            "ok": True,
            "teaching_class_id": body.teaching_class_id,
            "seats": body.seats,
        }

    @router.post("/ghost-seat")
    async def mock_ghost_seat(body: GhostSeatRequest) -> dict[str, Any]:
        cur = _require_state()
        if not cur.set_ghost_seat(body.teaching_class_id, enabled=body.enabled):
            raise HTTPException(status_code=404, detail="Unknown teaching_class_id")
        return {
            "ok": True,
            "teaching_class_id": body.teaching_class_id,
            "enabled": body.enabled,
        }

    @router.post("/expire-session")
    async def mock_expire_session() -> dict[str, Any]:
        cur = _require_state()
        cur.expire_current_session()
        return {"ok": True}

    @router.post("/rate-limit")
    async def mock_rate_limit(body: RateLimitRequest) -> dict[str, Any]:
        cur = _require_state()
        cur.set_rate_limit_responses(body.count)
        return {"ok": True, "count": cur.rate_limit_remaining}

    @router.post("/switch-batch")
    async def mock_switch_batch(body: SwitchBatchRequest) -> dict[str, Any]:
        cur = _require_state()
        cur.switch_active_batch(body.batch_code, body.batch_name)
        return {
            "ok": True,
            "batch_code": cur.active_batch_code,
            "batch_name": cur.active_batch_name,
        }

    @router.post("/set-select-error")
    async def mock_set_select_error(body: SelectErrorRequest) -> dict[str, Any]:
        cur = _require_state()
        cur.set_next_select_error(body.teaching_class_id, body.msg)
        return {
            "ok": True,
            "teaching_class_id": body.teaching_class_id,
            "msg": body.msg,
        }

    @router.post("/server-error")
    async def mock_server_error(body: ServerErrorRequest) -> dict[str, Any]:
        cur = _require_state()
        cur.set_server_error_responses(body.count, mode=body.mode)
        return {
            "ok": True,
            "count": cur.server_error_remaining,
            "mode": cur.server_error_mode,
        }

    @router.post("/portal-status")
    async def mock_portal_status(body: PortalStatusRequest) -> dict[str, Any]:
        cur = _require_state()
        cur.set_portal_closed(not body.open, status_code=body.status_code)
        return {
            "ok": True,
            "open": cur.portal_closed_status is None,
            "status_code": cur.portal_closed_status or 200,
        }

    @router.post("/batch-window")
    async def mock_batch_window(body: BatchWindowRequest) -> dict[str, Any]:
        cur = _require_state()
        batch = cur.set_active_batch_window(
            opens_in_sec=body.opens_in_sec,
            is_open=body.is_open,
        )
        if batch is None:
            raise HTTPException(status_code=404, detail="No active batch")
        return {
            "ok": True,
            "batch_code": batch.code,
            "begin_time": batch.begin_time,
            "end_time": batch.end_time,
            "is_open": batch.is_open,
        }

    @router.get("/state")
    async def mock_get_state() -> dict[str, Any]:
        cur = _require_state()
        return cur.summary()

    return router


async def _parse_form(request: Request) -> dict[str, str]:
    raw_body = (await request.body()).decode("utf-8", errors="replace")
    parsed = parse_qs(raw_body, keep_blank_values=True)
    return {k: v[0] if v else "" for k, v in parsed.items()}


def _record_request(
    state: MockYnuState,
    request: Request,
    form: dict[str, str] | None = None,
) -> None:
    safe_query_params = {
        k: "[REDACTED]" if k.lower() == "loginpwd" else v
        for k, v in request.query_params.items()
    }
    state.recorded_requests.append(
        {
            "method": request.method,
            "path": request.url.path,
            "query": "" if "loginPwd=" in request.url.query else request.url.query,
            "query_params": safe_query_params,
            "headers": {k.lower(): v for k, v in request.headers.items()},
            "cookies": dict(request.cookies),
            "form": dict(form) if form is not None else {},
        }
    )
    if len(state.recorded_requests) > 500:
        del state.recorded_requests[:-250]


def _check_auth_or_rate_limit(state: MockYnuState, request: Request) -> Response | None:
    if state.server_error_remaining > 0:
        state.server_error_remaining -= 1
        if state.server_error_mode == "502_html":
            return Response(
                content=(
                    "<html><head><title>502 Bad Gateway</title></head>"
                    "<body>nginx</body></html>"
                ),
                status_code=502,
                media_type="text/html",
            )
        if state.server_error_mode == "200_html":
            return Response(
                content="<html><body><h1>系统维护繁忙，请稍后再试</h1></body></html>",
                status_code=200,
                media_type="text/html",
            )
        return PlainTextResponse(
            content="Service Temporarily Unavailable (503)",
            status_code=503,
        )

    if state.rate_limit_remaining > 0:
        state.rate_limit_remaining -= 1
        return PlainTextResponse(
            content="访问过于频繁，触发安全防护(WAF)",
            status_code=403,
        )

    token = request.headers.get("token", "")
    weu = request.cookies.get("_WEU", "")
    jsessionid = request.cookies.get("JSESSIONID", "")

    session = state.active_sessions.get(token)
    if (
        session is None
        or not token
        or session.cookie_weu != weu
        or session.cookie_jsessionid != jsessionid
    ):
        return JSONResponse(
            status_code=401,
            content={"code": "-1", "msg": "登录状态已失效，请重新登录"},
        )
    return None


def _serialize_course_wire(course: MockCourseRecord) -> dict[str, Any]:
    return {
        "teachingClassID": course.teaching_class_id,
        "courseNumber": course.course_number,
        "courseName": course.course_name,
        "teacherName": course.teacher_name,
        "teachingClassType": course.course_type_code,
        "classCapacity": str(course.capacity),
        "numberOfSelected": str(course.selected_count),
        "numberOfFirstVolunteer": str(course.selected_count),
        "isFull": "1" if course.is_full else "0",
        "isConflict": "1" if course.is_conflict else "0",
        "conflictDesc": course.conflict_desc,
        "teachingPlace": course.teaching_place,
        "credit": course.credit,
        "campus": course.campus,
        "campusName": course.campus_name,
    }


def _handle_course_query(
    state: MockYnuState,
    allowed_types: set[str],
    nested: bool,
    form: dict[str, str],
) -> JSONResponse:
    raw_setting = form.get("querySetting", "")
    try:
        parsed = json.loads(raw_setting)
    except ValueError:
        return JSONResponse(status_code=400, content={"code": "0", "msg": "Invalid querySetting"})

    data = parsed.get("data") if isinstance(parsed, dict) else {}
    if not isinstance(data, dict):
        data = {}

    tc_type = str(data.get("teachingClassType") or "").strip()
    query_content = str(data.get("queryContent") or "").strip().lower()
    try:
        page_number = max(0, int(str(parsed.get("pageNumber", "0"))))
    except ValueError:
        page_number = 0
    try:
        page_size = max(1, int(str(parsed.get("pageSize", "50"))))
    except ValueError:
        page_size = 50

    matching = [
        c
        for c in state.courses.values()
        if c.course_type_code in allowed_types
        and (not tc_type or c.course_type_code == tc_type)
        and (
            not query_content
            or query_content in c.course_number.lower()
            or query_content in c.course_name.lower()
            or query_content in c.teacher_name.lower()
            or query_content in c.teaching_class_id.lower()
        )
    ]

    if nested:
        grouped: dict[str, list[MockCourseRecord]] = {}
        for course in matching:
            grouped.setdefault(course.course_number, []).append(course)
        nested_rows: list[dict[str, Any]] = []
        for course_number, members in grouped.items():
            first = members[0]
            nested_rows.append(
                {
                    "courseNumber": course_number,
                    "courseName": first.course_name,
                    "credit": first.credit,
                    "teachingClassType": first.course_type_code,
                    "tcList": [_serialize_course_wire(m) for m in members],
                }
            )
        total_count = len(nested_rows)
        start = page_number * page_size
        page_rows = nested_rows[start : start + page_size]
    else:
        flat_rows = [_serialize_course_wire(c) for c in matching]
        total_count = len(flat_rows)
        start = page_number * page_size
        page_rows = flat_rows[start : start + page_size]

    return JSONResponse(
        content={
            "code": "1",
            "msg": "ok",
            "totalCount": total_count,
            "dataList": page_rows,
        }
    )


def create_mock_ynu_app() -> tuple[FastAPI, MockYnuState]:
    """Create an in-process FastAPI simulator for all verified YNU endpoints + /_mock/* hooks."""
    state = MockYnuState()
    app = FastAPI(title="Mock YNU Course Selection Server")

    @app.get(f"{XSXK_PATH_PREFIX}/*default/index.do")
    async def index_page(request: Request) -> Response:
        _record_request(state, request)
        if state.portal_closed_status is not None:
            return Response(
                content="<html><body>选课系统暂未开放或正在维护</body></html>",
                status_code=state.portal_closed_status,
                media_type="text/html",
                headers={"Date": formatdate(usegmt=True)},
            )
        jsessionid = request.cookies.get("JSESSIONID") or f"MOCKJS-{secrets.token_hex(6)}"
        resp = Response(
            content="<html><body>YNU Mock XSXK</body></html>",
            media_type="text/html",
            headers={"Date": formatdate(usegmt=True)},
        )
        resp.set_cookie("JSESSIONID", jsessionid, path="/")
        return resp

    @app.get(f"{XSXK_PATH_PREFIX}/student/4/vcode.do")
    async def get_vcode_token(request: Request) -> Response:
        _record_request(state, request)
        vtoken = f"vtok-{secrets.token_hex(8)}"
        state.valid_vtokens[vtoken] = None
        while len(state.valid_vtokens) > 100:
            oldest = next(iter(state.valid_vtokens))
            state.valid_vtokens.pop(oldest, None)
        jsessionid = request.cookies.get("JSESSIONID") or f"MOCKJS-{secrets.token_hex(6)}"
        resp = JSONResponse(
            content={"code": "1", "msg": "ok", "data": {"token": vtoken}},
            headers={"Date": formatdate(usegmt=True)},
        )
        resp.set_cookie("JSESSIONID", jsessionid, path="/")
        return resp

    @app.get(f"{XSXK_PATH_PREFIX}/student/vcode/image.do")
    async def get_vcode_image(request: Request, vtoken: str = "") -> Response:
        _record_request(state, request)
        if not vtoken or vtoken not in state.valid_vtokens:
            return Response(status_code=404, content=b"invalid vtoken")
        return Response(content=MOCK_CAPTCHA_PNG, media_type="image/png")

    @app.get(f"{XSXK_PATH_PREFIX}/student/check/login.do")
    async def check_login(
        request: Request,
        timestrap: str = "",
        loginName: str = "",
        loginPwd: str = "",
        verifyCode: str = "",
        vtoken: str = "",
    ) -> Response:
        _record_request(state, request)
        if not timestrap:
            return JSONResponse(content={"code": "0", "msg": "缺少时间戳参数"})
        if not vtoken or vtoken not in state.valid_vtokens:
            return JSONResponse(content={"code": "0", "msg": "验证码已失效，请刷新"})
        state.valid_vtokens.pop(vtoken, None)

        if verifyCode.strip().lower() != VALID_MOCK_CAPTCHA:
            return JSONResponse(content={"code": "0", "msg": "验证码错误"})
        if not loginName.strip() or not loginPwd:
            return JSONResponse(content={"code": "0", "msg": "学号或密码不能为空"})

        token = f"mock-tok-{secrets.token_hex(12)}"
        weu = f"mock-weu-{secrets.token_hex(10)}"
        jsessionid = request.cookies.get("JSESSIONID") or f"MOCKJS-{secrets.token_hex(6)}"
        state.active_sessions[token] = MockSessionRecord(
            token=token,
            cookie_weu=weu,
            cookie_jsessionid=jsessionid,
            student_code=loginName.strip(),
        )
        resp = JSONResponse(
            content={"code": "1", "msg": "登录成功", "data": {"token": token}},
            headers={"Date": formatdate(usegmt=True)},
        )
        resp.set_cookie("_WEU", weu, path="/")
        resp.set_cookie("JSESSIONID", jsessionid, path="/")
        return resp

    @app.post(f"{XSXK_PATH_PREFIX}/student/xklcqr.do")
    async def confirm_batch(request: Request) -> Response:
        form = await _parse_form(request)
        _record_request(state, request, form=form)
        blocked = _check_auth_or_rate_limit(state, request)
        if blocked is not None:
            return blocked
        batch_code = form.get("electiveBatchCode", "").strip()
        student_code = form.get("studentCode", "").strip()
        if not batch_code or not student_code:
            return JSONResponse(content={"code": "0", "msg": "缺少批次或学号参数"})
        state.confirmed_batches.add((batch_code, student_code))
        return JSONResponse(content={"code": "1", "msg": "轮次确认成功"})

    @app.get(f"{XSXK_PATH_PREFIX}/student/{{student_code}}.do")
    async def get_student_profile(student_code: str, request: Request) -> Response:
        _record_request(state, request)
        blocked = _check_auth_or_rate_limit(state, request)
        if blocked is not None:
            return blocked
        batch_list = [
            {
                "code": b.code,
                "name": b.name,
                "beginTime": b.begin_time,
                "endTime": b.end_time,
                "currentTime": b.current_time,
                "active": "1" if b.is_open else "0",
                "typeName": b.type_name,
            }
            for b in state.batches
        ]
        return JSONResponse(
            content={
                "code": "1",
                "msg": "ok",
                "data": {
                    "studentCode": student_code,
                    "campus": "02",
                    "campusName": "呈贡校区",
                    "electiveBatchCode": state.active_batch_code,
                    "electiveBatchName": state.active_batch_name,
                    "electiveBatchList": batch_list,
                },
            }
        )

    @app.get(f"{XSXK_PATH_PREFIX}/elective/batch.do")
    async def list_batches(request: Request) -> Response:
        _record_request(state, request)
        blocked = _check_auth_or_rate_limit(state, request)
        if blocked is not None:
            return blocked
        return JSONResponse(
            content={
                "code": "1",
                "msg": "ok",
                "dataList": [
                    {
                        "code": b.code,
                        "name": b.name,
                        "beginTime": b.begin_time,
                        "endTime": b.end_time,
                        "currentTime": b.current_time,
                        "active": "1" if b.is_open else "0",
                        "typeName": b.type_name,
                    }
                    for b in state.batches
                ],
            }
        )

    @app.post(f"{XSXK_PATH_PREFIX}/elective/recommendedCourse.do")
    async def query_recommended_courses(request: Request) -> Response:
        form = await _parse_form(request)
        _record_request(state, request, form=form)
        blocked = _check_auth_or_rate_limit(state, request)
        if blocked is not None:
            return blocked
        return _handle_course_query(state, {"TJKC"}, nested=True, form=form)

    @app.post(f"{XSXK_PATH_PREFIX}/elective/programCourse.do")
    async def query_program_courses(request: Request) -> Response:
        form = await _parse_form(request)
        _record_request(state, request, form=form)
        blocked = _check_auth_or_rate_limit(state, request)
        if blocked is not None:
            return blocked
        return _handle_course_query(state, {"FANKC", "FAWKC", "TYKC"}, nested=True, form=form)

    @app.post(f"{XSXK_PATH_PREFIX}/elective/publicCourse.do")
    async def query_public_courses(request: Request) -> Response:
        form = await _parse_form(request)
        _record_request(state, request, form=form)
        blocked = _check_auth_or_rate_limit(state, request)
        if blocked is not None:
            return blocked
        return _handle_course_query(state, {"XGXK"}, nested=False, form=form)

    @app.post(f"{XSXK_PATH_PREFIX}/elective/volunteer.do")
    async def submit_volunteer(request: Request) -> Response:
        form = await _parse_form(request)
        _record_request(state, request, form=form)
        blocked = _check_auth_or_rate_limit(state, request)
        if blocked is not None:
            return blocked

        raw_param = form.get("addParam", "")
        try:
            parsed = json.loads(raw_param)
        except ValueError:
            return JSONResponse(status_code=400, content={"code": "0", "msg": "Invalid addParam"})

        data = parsed.get("data") if isinstance(parsed, dict) else {}
        if not isinstance(data, dict):
            return JSONResponse(
                status_code=400,
                content={"code": "0", "msg": "Missing addParam.data"},
            )

        tc_id = str(data.get("teachingClassId") or "").strip()
        if not tc_id or str(data.get("operationType") or "") != "1":
            return JSONResponse(content={"code": "0", "msg": "选课参数错误"})

        injected_error = state.next_select_errors.pop(tc_id, None)
        if injected_error is not None:
            return JSONResponse(content={"code": "0", "msg": injected_error})

        course = state.courses.get(tc_id)
        if course is None:
            return JSONResponse(content={"code": "0", "msg": "教学班不存在"})

        if tc_id in state.ghost_seat_ids:
            # Ghost seat: volunteer.do claims success, but courseResult.do never adds it.
            return JSONResponse(content={"code": "1", "msg": "选课成功"})

        already_selected = any(
            item["teachingClassID"] == tc_id for item in state.selected_courses
        )
        if already_selected:
            return JSONResponse(content={"code": "0", "msg": "已选该课程，不可重复选课"})

        if course.is_full or course.selected_count >= course.capacity:
            return JSONResponse(content={"code": "0", "msg": "课容量已满"})

        course.selected_count += 1
        if course.selected_count >= course.capacity:
            course.is_full = True

        state.selected_courses.append(
            {
                "teachingClassID": course.teaching_class_id,
                "courseName": course.course_name,
                "teacherName": course.teacher_name,
                "teachingPlace": course.teaching_place,
                "credit": course.credit,
                "courseTypeName": course.course_type_name,
                "campusName": course.campus_name,
                "isConflict": "1" if course.is_conflict else "0",
                "conflictDesc": course.conflict_desc,
            }
        )
        return JSONResponse(content={"code": "1", "msg": "选课成功"})

    @app.get(f"{XSXK_PATH_PREFIX}/elective/courseResult.do")
    async def list_selected_courses(request: Request) -> Response:
        _record_request(state, request)
        blocked = _check_auth_or_rate_limit(state, request)
        if blocked is not None:
            return blocked
        return JSONResponse(
            content={
                "code": "1",
                "msg": "ok",
                "dataList": list(state.selected_courses),
            }
        )

    @app.get(f"{XSXK_PATH_PREFIX}/elective/teachingTime.do")
    async def get_teaching_time(request: Request) -> Response:
        _record_request(state, request)
        blocked = _check_auth_or_rate_limit(state, request)
        if blocked is not None:
            return blocked
        return JSONResponse(
            content={
                "code": "1",
                "msg": "ok",
                "dataList": list(state.arranged_timetable),
            }
        )

    @app.get(f"{XSXK_PATH_PREFIX}/elective/noArranged.do")
    async def get_no_arranged(request: Request) -> Response:
        _record_request(state, request)
        blocked = _check_auth_or_rate_limit(state, request)
        if blocked is not None:
            return blocked
        return JSONResponse(
            content={
                "code": "1",
                "msg": "ok",
                "dataList": list(state.unarranged_timetable),
            }
        )

    app.include_router(create_mock_admin_router(state))
    return app, state


__all__ = [
    "MOCK_CAPTCHA_PNG",
    "MockBatchRecord",
    "MockCourseRecord",
    "MockSessionRecord",
    "MockYnuState",
    "VALID_MOCK_CAPTCHA",
    "create_mock_admin_router",
    "create_mock_ynu_app",
]
