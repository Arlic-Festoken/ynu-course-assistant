from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator
from email.utils import formatdate
from urllib.parse import parse_qs

import httpx
import pytest

from ynu_course_assistant.config import AppConfig
from ynu_course_assistant.mock_server import MockYnuState, create_mock_ynu_app
from ynu_course_assistant.protocol import (
    MAX_RETRY_AFTER_SEC,
    AuthContext,
    AuthExpiredSignal,
    CourseType,
    RateLimitSignal,
    UpstreamHttpError,
    YnuApiClient,
    YnuProtocolError,
    parse_retry_after,
)
from ynu_course_assistant.protocol.client import _sanitize_detail
from ynu_course_assistant.protocol.endpoints import (
    XSXK_PATH_PREFIX,
    normalize_base_url,
)

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


async def _login_helper(
    client: YnuApiClient,
    *,
    student_code: str = "2023100001",
    password: str = "ValidPass#123",
    generation: int = 1,
) -> AuthContext:
    captcha = await client.fetch_captcha()
    assert captcha.image_bytes.startswith(PNG_MAGIC)
    assert captcha.vtoken
    login = await client.submit_login(
        vtoken=captcha.vtoken,
        cookies=captcha.cookies,
        student_code=student_code,
        password=password,
        verify_code="1234",
    )
    return AuthContext(
        generation=generation,
        token=login.token,
        cookie_weu=login.cookie_weu,
        cookie_jsessionid=login.cookie_jsessionid,
    )


async def test_all_five_course_types_and_ghost_seat_parsing() -> None:
    # CourseType enum attributes & from_any matching
    assert CourseType.from_any("recommend") is CourseType.RECOMMEND
    assert CourseType.from_any("TJKC") is CourseType.RECOMMEND
    assert CourseType.from_any("推荐课程") is CourseType.RECOMMEND
    assert CourseType.from_any("fankc") is CourseType.MAJOR
    assert CourseType.from_any("cross-major") is CourseType.CROSS_MAJOR
    assert CourseType.from_any("FAWKC") is CourseType.CROSS_MAJOR
    assert CourseType.from_any("通识教育选修（素选）") is CourseType.PUBLIC
    assert CourseType.from_any("XGXK") is CourseType.PUBLIC
    assert CourseType.from_any("sport") is CourseType.SPORT
    assert CourseType.from_any("TYKC") is CourseType.SPORT
    assert CourseType.PUBLIC.nested_response is False
    assert all(ct.nested_response is True for ct in CourseType if ct is not CourseType.PUBLIC)
    with pytest.raises(ValueError, match="Unknown course type"):
        CourseType.from_any("NON_EXISTENT_CATEGORY")

    app, state = create_mock_ynu_app()
    transport = httpx.ASGITransport(app=app)
    client = YnuApiClient(
        base_url="http://mock.ynu.local",
        verify_tls=False,
        transport=transport,
    )
    try:
        creds = await _login_helper(client)
        profile = await client.get_student_profile(creds, "2023100001")
        assert profile.batch_code

        expected_endpoints = {
            CourseType.RECOMMEND: "recommendedCourse.do",
            CourseType.MAJOR: "programCourse.do",
            CourseType.CROSS_MAJOR: "programCourse.do",
            CourseType.PUBLIC: "publicCourse.do",
            CourseType.SPORT: "programCourse.do",
        }

        for course_type, expected_ep in expected_endpoints.items():
            assert course_type.endpoint == expected_ep
            page = await client.query_courses(
                creds,
                student_code="2023100001",
                campus=profile.campus,
                batch_code=profile.batch_code,
                course_type=course_type,
                query_content="",
                page_number=0,
                page_size=50,
            )
            assert page.items, f"Expected seeded courses for {course_type}"
            assert page.page_number == 0
            assert page.page_size == 50
            assert all(item.course_type_code == course_type.code for item in page.items)

            # Verify wire format of latest query request
            last_req = state.recorded_requests[-1]
            assert last_req["path"].endswith(f"/elective/{expected_ep}")
            assert "token=" not in last_req["query"]
            assert last_req["headers"]["token"] == creds.token
            assert last_req["headers"]["x-requested-with"] == "XMLHttpRequest"
            assert last_req["headers"]["origin"] == "http://mock.ynu.local"
            assert (
                f"*default/grablessons.do?token={creds.token}"
                in last_req["headers"]["referer"]
            )
            query_setting = json.loads(last_req["form"]["querySetting"])
            assert query_setting["pageNumber"] == "0"
            assert query_setting["pageSize"] == "50"
            assert query_setting["data"]["isMajor"] == "1"
            assert query_setting["data"]["campus"] == profile.campus
            assert query_setting["data"]["teachingClassType"] == course_type.code
            assert query_setting["data"]["checkConflict"] == "2"
            assert query_setting["data"]["checkCapacity"] == "2"

        # Verify ghost-seat isFull="1" defense & conflict fields on RECOMMEND
        rec_page = await client.query_courses(
            creds,
            student_code="2023100001",
            campus=profile.campus,
            batch_code=profile.batch_code,
            course_type=CourseType.RECOMMEND,
            query_content="",
        )
        by_id = {item.teaching_class_id: item for item in rec_page.items}

        # TC_TJKC_FULL_FLAG has capacity=40, selected=38, isFull="1" -> remain MUST be 0
        ghost_flag_course = by_id["TC_TJKC_FULL_FLAG"]
        assert ghost_flag_course.capacity == 40
        assert ghost_flag_course.selected_count == 38
        assert ghost_flag_course.is_full is True
        assert ghost_flag_course.remain == 0

        # TC_TJKC_002 has conflict flag and description preserved
        conflict_course = by_id["TC_TJKC_002"]
        assert conflict_course.is_conflict is True
        assert "冲突" in conflict_course.conflict_desc

        # Verify volunteer.do wire format uses teachingClassId (lowercase d) & isMajor="1"
        code, msg = await client.submit_selection(
            creds,
            student_code="2023100001",
            campus=profile.campus,
            batch_code=profile.batch_code,
            teaching_class_id="TC_FAWKC_001",
            course_type=CourseType.CROSS_MAJOR,
        )
        assert code == "1"
        assert msg
        vol_req = state.recorded_requests[-1]
        assert vol_req["path"].endswith("/elective/volunteer.do")
        assert "token=" not in vol_req["query"]
        add_param = json.loads(vol_req["form"]["addParam"])
        assert add_param["data"] == {
            "operationType": "1",
            "studentCode": "2023100001",
            "electiveBatchCode": profile.batch_code,
            "teachingClassId": "TC_FAWKC_001",
            "teachingClassType": "FAWKC",
            "isMajor": "1",
            "campus": profile.campus,
        }
        assert "teachingClassID" not in add_param["data"]
    finally:
        await client.aclose()

    # Edge-case parser test via MockTransport:
    # - malformed classCapacity / numberOfSelected
    # - numberOfFirstVolunteer fallback
    # - flat response on nested category & nested response on flat category
    def custom_handler(request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode("utf-8"))
        qs = json.loads(form["querySetting"][0])
        tc_type = qs["data"]["teachingClassType"]
        if tc_type == "TJKC":
            # Return flat items with malformed numbers & fallback field
            return httpx.Response(
                200,
                json={
                    "code": "1",
                    "totalCount": 3,
                    "dataList": [
                        {
                            "teachingClassID": "BAD_CAP",
                            "courseNumber": "X101",
                            "courseName": "异常容量课",
                            "classCapacity": "not-a-number",
                            "numberOfSelected": "10",
                            "isFull": "0",
                            "isConflict": "true",
                            "conflictDesc": "时间重叠",
                        },
                        {
                            "teachingClassID": "BAD_SEL",
                            "courseNumber": "X102",
                            "courseName": "异常已选课",
                            "classCapacity": "40",
                            "numberOfSelected": "N/A",
                            "isFull": "0",
                        },
                        {
                            "teachingClassID": "FALLBACK_VOL",
                            "courseNumber": "X103",
                            "courseName": "第一志愿回退课",
                            "classCapacity": "50",
                            "numberOfFirstVolunteer": "46",
                            "isFull": 0,
                        },
                    ],
                },
            )
        # Return nested tcList on XGXK (normally flat) with truthy boolean isFull=True
        return httpx.Response(
            200,
            json={
                "code": "1",
                "totalCount": 1,
                "dataList": [
                    {
                        "courseNumber": "G900",
                        "courseName": "嵌套素选课",
                        "credit": "2.0",
                        "tcList": [
                            {
                                "teachingClassID": "NESTED_XGXK_1",
                                "teacherName": "测试老师",
                                "classCapacity": 30,
                                "numberOfSelected": 25,
                                "isFull": True,
                                "isConflict": 1,
                                "conflictDesc": "与必修课冲突",
                            }
                        ],
                    }
                ],
            },
        )

    edge_client = YnuApiClient(
        base_url="https://xk.ynu.edu.cn/xsxkapp/sys/xsxkapp",
        transport=httpx.MockTransport(custom_handler),
    )
    fake_creds = AuthContext(
        generation=1,
        token="tok-edge",
        cookie_weu="weu-edge",
        cookie_jsessionid="js-edge",
    )
    try:
        tjkc_page = await edge_client.query_courses(
            fake_creds,
            student_code="2023100001",
            campus="02",
            batch_code="B1",
            course_type=CourseType.RECOMMEND,
            query_content="",
        )
        tjkc_map = {c.teaching_class_id: c for c in tjkc_page.items}
        assert tjkc_map["BAD_CAP"].capacity == 0
        assert tjkc_map["BAD_CAP"].selected_count == 10
        assert tjkc_map["BAD_CAP"].remain == 0
        assert tjkc_map["BAD_CAP"].is_conflict is True
        assert tjkc_map["BAD_CAP"].conflict_desc == "时间重叠"

        assert tjkc_map["BAD_SEL"].capacity == 40
        assert tjkc_map["BAD_SEL"].selected_count == 0
        assert tjkc_map["BAD_SEL"].remain == 0

        assert tjkc_map["FALLBACK_VOL"].capacity == 50
        assert tjkc_map["FALLBACK_VOL"].selected_count == 46
        assert tjkc_map["FALLBACK_VOL"].remain == 4

        xgxk_page = await edge_client.query_courses(
            fake_creds,
            student_code="2023100001",
            campus="02",
            batch_code="B1",
            course_type=CourseType.PUBLIC,
            query_content="",
        )
        assert len(xgxk_page.items) == 1
        nested_item = xgxk_page.items[0]
        assert nested_item.teaching_class_id == "NESTED_XGXK_1"
        assert nested_item.course_name == "嵌套素选课"
        assert nested_item.credit == "2.0"
        assert nested_item.is_full is True
        assert nested_item.remain == 0
        assert nested_item.is_conflict is True
        assert nested_item.conflict_desc == "与必修课冲突"
    finally:
        await edge_client.aclose()


async def test_login_flow_batch_confirm_and_clock_sync(app_config: AppConfig) -> None:
    assert normalize_base_url("https://xk.ynu.edu.cn/") == (
        f"https://xk.ynu.edu.cn{XSXK_PATH_PREFIX}"
    )
    assert normalize_base_url(f"https://xk.ynu.edu.cn{XSXK_PATH_PREFIX}/") == (
        f"https://xk.ynu.edu.cn{XSXK_PATH_PREFIX}"
    )

    # Confirm zero deleteVolunteer endpoint/method exists
    assert not hasattr(YnuApiClient, "delete_selection")
    assert not hasattr(YnuApiClient, "drop_course")

    # Verify default certifi TLS context initializes cleanly with zero warnings
    tls_client = YnuApiClient(base_url="https://xk.ynu.edu.cn", verify_tls=True)
    await tls_client.aclose()

    app, state = create_mock_ynu_app()
    transport = httpx.ASGITransport(app=app)
    client = YnuApiClient.from_config(app_config, transport=transport)
    try:
        reachable, status_code, latency_ms, offset_ms, detail = await client.probe_reachability()
        assert reachable is True
        assert status_code == 200
        assert latency_ms >= 0.0
        assert abs(offset_ms) < 5_000
        assert detail

        synced_offset = await client.sync_clock()
        assert abs(synced_offset) < 5_000

        # Invalid captcha rejected cleanly
        bad_captcha = await client.fetch_captcha()
        assert bad_captcha.image_bytes.startswith(PNG_MAGIC)
        with pytest.raises(YnuProtocolError, match="验证码"):
            await client.submit_login(
                vtoken=bad_captcha.vtoken,
                cookies=bad_captcha.cookies,
                student_code="2023100001",
                password="MyPassword!1",
                verify_code="9999",
            )

        # Valid login flow
        captcha = await client.fetch_captcha()
        login = await client.submit_login(
            vtoken=captcha.vtoken,
            cookies=captcha.cookies,
            student_code="2023100001",
            password="MyPassword!1",
            verify_code="1234",
        )
        assert login.token
        assert login.cookie_weu
        assert login.cookie_jsessionid

        # Check login.do used 'timestrap' (sic!) and Referer index.do
        login_req = next(
            r
            for r in reversed(state.recorded_requests)
            if r["path"].endswith("/student/check/login.do")
        )
        assert "timestrap" in login_req["query_params"]
        assert login_req["query_params"]["loginName"] == "2023100001"
        assert "*default/index.do" in login_req["headers"]["referer"]

        creds = AuthContext(
            generation=1,
            token=login.token,
            cookie_weu=login.cookie_weu,
            cookie_jsessionid=login.cookie_jsessionid,
        )

        profile = await client.get_student_profile(creds, "2023100001")
        assert profile.student_code == "2023100001"
        assert profile.campus == "02"
        assert profile.campus_name == "呈贡校区"
        assert profile.batch_code == state.active_batch_code

        batches = await client.list_batches(creds)
        assert len(batches) >= 1
        open_batches = [b for b in batches if b.is_open]
        assert len(open_batches) == 1
        assert open_batches[0].code == profile.batch_code

        confirmed = await client.confirm_batch(creds, "2023100001", profile.batch_code)
        assert confirmed is True
        assert (profile.batch_code, "2023100001") in state.confirmed_batches
        confirm_req = state.recorded_requests[-1]
        assert confirm_req["path"].endswith("/student/xklcqr.do")
        assert "*default/index.do" in confirm_req["headers"]["referer"]

        # Selected courses before and after selection
        initial_selected = await client.list_selected_courses(
            creds,
            student_code="2023100001",
            batch_code=profile.batch_code,
        )
        assert len(initial_selected) >= 1

        code, _msg = await client.submit_selection(
            creds,
            student_code="2023100001",
            campus=profile.campus,
            batch_code=profile.batch_code,
            teaching_class_id="TC_TYKC_002",
            course_type=CourseType.SPORT,
        )
        assert code == "1"

        updated_selected = await client.list_selected_courses(
            creds,
            student_code="2023100001",
            batch_code=profile.batch_code,
        )
        selected_ids = {s.teaching_class_id for s in updated_selected}
        assert "TC_TYKC_002" in selected_ids

        # Timetable snapshot
        timetable = await client.get_timetable(
            creds,
            student_code="2023100001",
            batch_code=profile.batch_code,
        )
        assert len(timetable.arranged) >= 1
        assert timetable.arranged[0].day_of_week >= 1
        assert timetable.arranged[0].course_name
        assert len(timetable.unarranged) >= 1
        assert all(isinstance(v, str) for row in timetable.unarranged for v in row.values())
    finally:
        await client.aclose()

    # Deterministic clock offset test (+12 seconds server clock)
    future_ts = time.time() + 12.0
    future_date = formatdate(timeval=future_ts, usegmt=True)

    def offset_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="ok", headers={"Date": future_date})

    offset_client = YnuApiClient(
        base_url="https://xk.ynu.edu.cn",
        transport=httpx.MockTransport(offset_handler),
    )
    try:
        offset = await offset_client.sync_clock()
        assert 9_000 <= offset <= 15_000
    finally:
        await offset_client.aclose()


async def test_login_redacts_password_and_token_on_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_password = "MySuperSecretPwd!99"
    secret_token = "TopSecretSessionToken_XYZ789"
    caplog.set_level(logging.DEBUG)

    for exc_factory in (
        lambda req: httpx.ReadTimeout(f"Timed out requesting {req.url}", request=req),
        lambda req: httpx.ConnectError(f"Failed connecting to {req.url}", request=req),
    ):
        def failing_login_handler(
            request: httpx.Request,
            factory: object = exc_factory,
        ) -> httpx.Response:
            assert callable(factory)
            raise factory(request)

        client = YnuApiClient(
            base_url="https://xk.ynu.edu.cn/xsxkapp/sys/xsxkapp",
            transport=httpx.MockTransport(failing_login_handler),
        )
        try:
            with pytest.raises(YnuProtocolError) as exc_info:
                await client.submit_login(
                    vtoken="vt-123",
                    cookies={"JSESSIONID": "js-1"},
                    student_code="2023100001",
                    password=secret_password,
                    verify_code="1234",
                )
            err_text = str(exc_info.value)
            assert secret_password not in err_text
            assert "loginPwd=" not in err_text
            assert exc_info.value.__cause__ is None
            assert secret_password not in caplog.text
            assert "loginPwd=" not in caplog.text
        finally:
            await client.aclose()

    # Authenticated request failure must never leak token in exception text or logs
    def failing_auth_handler(request: httpx.Request) -> httpx.Response:
        if "batch.do" in str(request.url):
            raise httpx.ConnectError(
                f"Connection reset with referer={request.headers.get('referer')}",
                request=request,
            )
        return httpx.Response(
            401,
            text=f"登录失效 token={secret_token}",
            headers={"Location": f"https://xk.ynu.edu.cn/login?token={secret_token}"},
        )

    auth_client = YnuApiClient(
        base_url="https://xk.ynu.edu.cn/xsxkapp/sys/xsxkapp",
        transport=httpx.MockTransport(failing_auth_handler),
    )
    creds = AuthContext(
        generation=3,
        token=secret_token,
        cookie_weu="weu-secret-value",
        cookie_jsessionid="js-secret-value",
    )
    try:
        assert secret_token not in repr(creds)

        with pytest.raises(UpstreamHttpError) as net_exc:
            await auth_client.list_batches(creds)
        assert secret_token not in str(net_exc.value)
        assert net_exc.value.__cause__ is None

        with pytest.raises(AuthExpiredSignal) as auth_exc:
            await auth_client.query_courses(
                creds,
                student_code="2023100001",
                campus="02",
                batch_code="B1",
                course_type=CourseType.PUBLIC,
                query_content="",
            )
        assert auth_exc.value.generation == 3
        assert secret_token not in str(auth_exc.value)
        assert secret_token not in auth_exc.value.detail
        assert secret_token not in caplog.text
    finally:
        await auth_client.aclose()


async def test_auth_expired_vs_rate_limit_403_classification() -> None:
    # Direct classification assertions
    assert YnuApiClient.is_rate_limit_response(403, "", "访问过于频繁/WAF") is True
    assert YnuApiClient.is_auth_expired_response(403, "", "访问过于频繁/WAF", None) is False

    assert YnuApiClient.is_auth_expired_response(403, "", "登录状态已失效", None) is True
    assert YnuApiClient.is_rate_limit_response(403, "", "登录状态已失效") is False

    assert (
        YnuApiClient.is_auth_expired_response(
            403,
            "https://xk.ynu.edu.cn/login",
            "",
            None,
        )
        is True
    )
    assert YnuApiClient.is_rate_limit_response(403, "https://xk.ynu.edu.cn/login", "") is False

    assert YnuApiClient.is_auth_expired_response(401, "", "Unauthorized", None) is True
    assert YnuApiClient.is_rate_limit_response(401, "", "Unauthorized") is False

    assert (
        YnuApiClient.is_auth_expired_response(
            302,
            "/xsxkapp/*default/index.do",
            "",
            None,
        )
        is True
    )
    assert YnuApiClient.is_rate_limit_response(302, "/xsxkapp/*default/index.do", "") is False

    assert (
        YnuApiClient.is_auth_expired_response(
            200,
            "",
            '{"code": "-1", "msg": "会话超时"}',
            {"code": "-1", "msg": "会话超时"},
        )
        is True
    )
    assert (
        YnuApiClient.is_auth_expired_response(
            200,
            "",
            '{"code": "0", "msg": "Token已过期"}',
            {"code": "0", "msg": "Token已过期"},
        )
        is True
    )
    # Normal code=="1" response containing word "Session" in course name must NOT be flagged
    assert (
        YnuApiClient.is_auth_expired_response(
            200,
            "",
            '{"code": "1", "dataList": [{"courseName": "Web Session与Token安全"}]}',
            {"code": "1", "dataList": [{"courseName": "Web Session与Token安全"}]},
        )
        is False
    )

    assert YnuApiClient.is_rate_limit_response(429, "", "Too Many Requests") is True
    assert YnuApiClient.is_auth_expired_response(429, "", "Too Many Requests", None) is False
    assert (
        YnuApiClient.is_auth_expired_response(
            429,
            "",
            '{"code": "-1", "msg": "Too Many Requests"}',
            {"code": "-1", "msg": "Too Many Requests"},
        )
        is False
    )
    assert (
        YnuApiClient.is_auth_expired_response(
            429,
            "",
            '{"code": "0", "msg": "token rate limit"}',
            {"code": "0", "msg": "token rate limit"},
        )
        is False
    )
    assert (
        YnuApiClient.is_auth_expired_response(
            500,
            "",
            '{"code": "-1", "msg": "Internal Server Error"}',
            {"code": "-1", "msg": "Internal Server Error"},
        )
        is False
    )
    assert (
        YnuApiClient.is_auth_expired_response(
            503,
            "",
            '{"code": "0", "msg": "session backend unavailable"}',
            {"code": "0", "msg": "session backend unavailable"},
        )
        is False
    )

    # End-to-end exception raising through YnuApiClient
    responses = [
        httpx.Response(403, text="访问过于频繁/WAF拦截"),
        httpx.Response(403, text="登录状态已失效，请重新登录"),
        httpx.Response(401, text="Unauthorized"),
        httpx.Response(302, headers={"Location": "https://xk.ynu.edu.cn/login"}),
        httpx.Response(200, json={"code": "-1", "msg": "未登录"}),
        httpx.Response(429, text="Too Many Requests"),
        httpx.Response(429, json={"code": "-1", "msg": "Too Many Requests"}),
        httpx.Response(429, json={"code": "0", "msg": "token rate limit"}),
        httpx.Response(500, json={"code": "-1", "msg": "Internal Error"}),
        httpx.Response(502, text="Bad Gateway"),
    ]
    idx = 0

    def seq_handler(request: httpx.Request) -> httpx.Response:
        nonlocal idx
        resp = responses[idx]
        idx += 1
        return resp

    client = YnuApiClient(
        base_url="https://xk.ynu.edu.cn",
        transport=httpx.MockTransport(seq_handler),
    )
    creds = AuthContext(
        generation=7,
        token="tok-7",
        cookie_weu="weu-7",
        cookie_jsessionid="js-7",
    )
    try:
        with pytest.raises(RateLimitSignal) as rl403:
            await client.list_batches(creds)
        assert rl403.value.status_code == 403

        with pytest.raises(AuthExpiredSignal) as auth403:
            await client.list_batches(creds)
        assert auth403.value.generation == 7

        with pytest.raises(AuthExpiredSignal) as auth401:
            await client.list_batches(creds)
        assert auth401.value.generation == 7

        with pytest.raises(AuthExpiredSignal) as auth302:
            await client.list_batches(creds)
        assert auth302.value.generation == 7

        with pytest.raises(AuthExpiredSignal) as auth_neg1:
            await client.list_batches(creds)
        assert auth_neg1.value.generation == 7

        with pytest.raises(RateLimitSignal) as rl429:
            await client.list_batches(creds)
        assert rl429.value.status_code == 429

        with pytest.raises(RateLimitSignal) as rl429_json:
            await client.list_batches(creds)
        assert rl429_json.value.status_code == 429

        with pytest.raises(RateLimitSignal) as rl429_token_msg:
            await client.list_batches(creds)
        assert rl429_token_msg.value.status_code == 429

        with pytest.raises(UpstreamHttpError) as err500_json:
            await client.list_batches(creds)
        assert err500_json.value.status_code == 500

        with pytest.raises(UpstreamHttpError) as err502:
            await client.list_batches(creds)
        assert err502.value.status_code == 502
    finally:
        await client.aclose()


async def test_403_json_mutually_exclusive_and_http200_business_errors() -> None:
    waf_json = {"code": "-1", "msg": "访问过于频繁"}
    waf_text = json.dumps(waf_json, ensure_ascii=False)
    assert YnuApiClient.is_auth_expired_response(403, "", waf_text, waf_json) is False
    assert YnuApiClient.is_rate_limit_response(403, "", waf_text) is True

    round_expired = {"code": "0", "msg": "该选课轮次已过期"}
    no_course_perm = {"code": "0", "msg": "未获得该课程选课授权"}
    assert (
        YnuApiClient.is_auth_expired_response(
            200,
            "",
            json.dumps(round_expired, ensure_ascii=False),
            round_expired,
        )
        is False
    )
    assert (
        YnuApiClient.is_auth_expired_response(
            200,
            "",
            json.dumps(no_course_perm, ensure_ascii=False),
            no_course_perm,
        )
        is False
    )

    responses = [
        httpx.Response(403, json=waf_json),
        httpx.Response(200, json=round_expired),
        httpx.Response(200, json=no_course_perm),
    ]
    idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal idx
        resp = responses[idx]
        idx += 1
        return resp

    client = YnuApiClient(
        base_url="https://xk.ynu.edu.cn",
        transport=httpx.MockTransport(handler),
    )
    creds = AuthContext(
        generation=4,
        token="tok-4",
        cookie_weu="weu-4",
        cookie_jsessionid="js-4",
    )
    try:
        with pytest.raises(RateLimitSignal) as rl_exc:
            await client.list_batches(creds)
        assert rl_exc.value.status_code == 403

        with pytest.raises(YnuProtocolError, match="该选课轮次已过期") as biz1:
            await client.list_batches(creds)
        assert not isinstance(biz1.value, AuthExpiredSignal)

        with pytest.raises(YnuProtocolError, match="未获得该课程选课授权") as biz2:
            await client.list_batches(creds)
        assert not isinstance(biz2.value, AuthExpiredSignal)
    finally:
        await client.aclose()


async def test_cookie_jar_isolation_and_duplicate_path_scoped_set_cookie() -> None:
    seen_cookies: list[str] = []

    def isolation_handler(request: httpx.Request) -> httpx.Response:
        seen_cookies.append(request.headers.get("cookie", ""))
        return httpx.Response(
            200,
            json={"code": "1", "dataList": []},
            headers=[
                ("set-cookie", "_WEU=leaked-from-server; Path=/"),
                ("set-cookie", "JSESSIONID=leaked-js; Path=/"),
            ],
        )

    client = YnuApiClient(
        base_url="https://xk.ynu.edu.cn",
        transport=httpx.MockTransport(isolation_handler),
    )
    creds_a = AuthContext(
        generation=1,
        token="tok-a",
        cookie_weu="weu-a",
        cookie_jsessionid="js-a",
    )
    creds_b = AuthContext(
        generation=2,
        token="tok-b",
        cookie_weu="weu-b",
        cookie_jsessionid="js-b",
    )
    try:
        await client.list_batches(creds_a)
        assert len(client._client.cookies) == 0

        await client.list_batches(creds_b)
        assert len(client._client.cookies) == 0
        assert seen_cookies == [
            "_WEU=weu-a; JSESSIONID=js-a",
            "_WEU=weu-b; JSESSIONID=js-b",
        ]
    finally:
        await client.aclose()

    # Duplicate path-scoped Set-Cookie headers (Path=/xsxkapp + Path=/) must avoid CookieConflict
    def dup_cookie_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("*default/index.do"):
            return httpx.Response(
                200,
                text="ok",
                headers=[
                    ("set-cookie", "JSESSIONID=scoped-init; Path=/xsxkapp"),
                    ("set-cookie", "JSESSIONID=root-init; Path=/"),
                ],
            )
        if path.endswith("/student/4/vcode.do"):
            return httpx.Response(
                200,
                json={"code": "1", "data": {"token": "vt-dup"}},
                headers=[
                    ("set-cookie", "JSESSIONID=scoped-vcode; Path=/xsxkapp"),
                    ("set-cookie", "JSESSIONID=root-vcode; Path=/"),
                ],
            )
        if path.endswith("/student/vcode/image.do"):
            return httpx.Response(
                200,
                content=PNG_MAGIC + b"payload",
                headers={"content-type": "image/png"},
            )
        if path.endswith("/student/check/login.do"):
            return httpx.Response(
                200,
                json={"code": "1", "data": {"token": "tok-dup"}},
                headers=[
                    ("set-cookie", "JSESSIONID=scoped-login; Path=/xsxkapp"),
                    ("set-cookie", "JSESSIONID=root-login; Path=/"),
                    ("set-cookie", "_WEU=scoped-weu; Path=/xsxkapp"),
                    ("set-cookie", "_WEU=root-weu; Path=/"),
                ],
            )
        return httpx.Response(404, text="not found")

    dup_client = YnuApiClient(
        base_url="https://xk.ynu.edu.cn",
        transport=httpx.MockTransport(dup_cookie_handler),
    )
    try:
        captcha = await dup_client.fetch_captcha()
        assert captcha.cookies["JSESSIONID"] == "scoped-vcode"
        login = await dup_client.submit_login(
            vtoken=captcha.vtoken,
            cookies=captcha.cookies,
            student_code="2023100001",
            password="ValidPass#1",
            verify_code="1234",
        )
        assert login.cookie_jsessionid == "scoped-login"
        assert login.cookie_weu == "scoped-weu"
    finally:
        await dup_client.aclose()


async def test_submit_login_http_errors_and_quote_plus_redaction() -> None:
    secret_with_spaces = "My Pass! 99"
    responses = [
        httpx.Response(429, text="Too Many Requests"),
        httpx.Response(403, text="访问过于频繁，触发安全防护(WAF)"),
        httpx.Response(503, text="Service Unavailable"),
        httpx.Response(200, text="<html><body>Not JSON</body></html>"),
        httpx.Response(
            200,
            json={
                "code": "0",
                "msg": "密码错误: My+Pass%21+99 / My%20Pass%21%2099 / My Pass! 99",
            },
        ),
    ]
    idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal idx
        resp = responses[idx]
        idx += 1
        return resp

    client = YnuApiClient(
        base_url="https://xk.ynu.edu.cn",
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(RateLimitSignal) as rl429:
            await client.submit_login("vt", {}, "2023100001", secret_with_spaces, "1234")
        assert rl429.value.status_code == 429

        with pytest.raises(RateLimitSignal) as rl403:
            await client.submit_login("vt", {}, "2023100001", secret_with_spaces, "1234")
        assert rl403.value.status_code == 403

        with pytest.raises(UpstreamHttpError) as err503:
            await client.submit_login("vt", {}, "2023100001", secret_with_spaces, "1234")
        assert err503.value.status_code == 503

        with pytest.raises(UpstreamHttpError) as err_nonjson:
            await client.submit_login("vt", {}, "2023100001", secret_with_spaces, "1234")
        assert err_nonjson.value.status_code == 200

        with pytest.raises(YnuProtocolError) as err_pwd:
            await client.submit_login("vt", {}, "2023100001", secret_with_spaces, "1234")
        msg = str(err_pwd.value)
        assert secret_with_spaces not in msg
        assert "My+Pass%21+99" not in msg
        assert "My%20Pass%21%2099" not in msg
    finally:
        await client.aclose()


async def test_fetch_captcha_rate_limit_classification() -> None:
    def make_client(
        image_status: int,
        image_body: str,
        *,
        content_type: str = "text/plain",
    ) -> YnuApiClient:
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("*default/index.do"):
                return httpx.Response(200, text="ok")
            if path.endswith("/student/4/vcode.do"):
                return httpx.Response(200, json={"code": "1", "data": {"token": "vt-rate"}})
            if path.endswith("/student/vcode/image.do"):
                return httpx.Response(
                    image_status,
                    text=image_body,
                    headers={"content-type": content_type},
                )
            return httpx.Response(404, text="not found")

        return YnuApiClient(
            base_url="https://xk.ynu.edu.cn",
            transport=httpx.MockTransport(handler),
        )

    for status_code, body in (
        (429, "Too Many Requests"),
        (403, "访问过于频繁，触发安全防护(WAF)"),
    ):
        client = make_client(status_code, body)
        try:
            with pytest.raises(RateLimitSignal) as rl_exc:
                await client.fetch_captcha()
            assert rl_exc.value.status_code == status_code
        finally:
            await client.aclose()

    err_client = make_client(500, "Internal Server Error")
    try:
        with pytest.raises(UpstreamHttpError) as err_exc:
            await err_client.fetch_captcha()
        assert err_exc.value.status_code == 500
    finally:
        await err_client.aclose()

    # HTTP 200 non-image HTML response must be rejected (not returned as image_bytes)
    html_client = make_client(
        200,
        "<html><body>Service Maintenance</body></html>",
        content_type="text/html; charset=utf-8",
    )
    try:
        with pytest.raises(UpstreamHttpError) as html_exc:
            await html_client.fetch_captcha()
        assert html_exc.value.status_code == 200
    finally:
        await html_client.aclose()

    waf_html_client = make_client(
        200,
        "<html><body>访问过于频繁，触发安全防护(WAF)</body></html>",
        content_type="text/html; charset=utf-8",
    )
    try:
        with pytest.raises(RateLimitSignal) as waf_exc:
            await waf_html_client.fetch_captcha()
        assert waf_exc.value.status_code == 200
    finally:
        await waf_html_client.aclose()


async def test_get_timetable_validates_first_and_paces_between_requests() -> None:
    events: list[str] = []

    def success_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/elective/teachingTime.do"):
            events.append("teachingTime")
            return httpx.Response(
                200,
                json={
                    "code": "1",
                    "dataList": [
                        {
                            "dayOfWeek": 2,
                            "beginSection": 3,
                            "endSection": 4,
                            "courseName": "线性代数",
                            "teacherName": "刘老师",
                            "teachingPlace": "格物楼1203",
                            "weekName": "1-16周",
                        }
                    ],
                },
            )
        if request.url.path.endswith("/elective/noArranged.do"):
            events.append("noArranged")
            return httpx.Response(
                200,
                json={"code": "1", "dataList": [{"courseName": "劳动实践"}]},
            )
        return httpx.Response(404, text="not found")

    async def pace() -> None:
        events.append("pace")

    creds = AuthContext(
        generation=1,
        token="tok-tt",
        cookie_weu="weu-tt",
        cookie_jsessionid="js-tt",
    )
    client = YnuApiClient(
        base_url="https://xk.ynu.edu.cn",
        transport=httpx.MockTransport(success_handler),
    )
    try:
        snap = await client.get_timetable(
            creds,
            student_code="2023100001",
            batch_code="B1",
            between_requests=pace,
        )
        assert events == ["teachingTime", "pace", "noArranged"]
        assert len(snap.arranged) == 1
        assert snap.arranged[0].course_name == "线性代数"
        assert snap.unarranged == [{"courseName": "劳动实践"}]
    finally:
        await client.aclose()

    # If teachingTime.do fails with code != "1", neither between_requests nor noArranged.do runs
    fail_events: list[str] = []

    def fail_first_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/elective/teachingTime.do"):
            fail_events.append("teachingTime")
            return httpx.Response(200, json={"code": "0", "msg": "课表暂未开放"})
        fail_events.append("noArranged")
        return httpx.Response(200, json={"code": "1", "dataList": []})

    async def fail_pace() -> None:
        fail_events.append("pace")

    fail_client = YnuApiClient(
        base_url="https://xk.ynu.edu.cn",
        transport=httpx.MockTransport(fail_first_handler),
    )
    try:
        with pytest.raises(YnuProtocolError, match="课表暂未开放"):
            await fail_client.get_timetable(
                creds,
                student_code="2023100001",
                batch_code="B1",
                between_requests=fail_pace,
            )
        assert fail_events == ["teachingTime"]
    finally:
        await fail_client.aclose()


async def test_mock_server_admin_hooks() -> None:
    app, state = create_mock_ynu_app()
    assert isinstance(state, MockYnuState)
    transport = httpx.ASGITransport(app=app)
    client = YnuApiClient(base_url="http://mock.ynu.local", transport=transport)
    admin = httpx.AsyncClient(transport=transport, base_url="http://mock.ynu.local")
    try:
        creds = await _login_helper(client, generation=2)
        profile = await client.get_student_profile(creds, "2023100001")

        # 1. GET /_mock/state returns structured summary without leaking tokens
        state_resp = await admin.get("/_mock/state")
        assert state_resp.status_code == 200
        state_json = state_resp.json()
        assert state_json["active_batch_code"] == profile.batch_code
        assert creds.token not in state_resp.text

        # 2. POST /_mock/release-seat opens seats on a full course (TC_TJKC_001)
        before_page = await client.query_courses(
            creds,
            student_code="2023100001",
            campus=profile.campus,
            batch_code=profile.batch_code,
            course_type=CourseType.RECOMMEND,
            query_content="CS101",
        )
        tc1_before = next(i for i in before_page.items if i.teaching_class_id == "TC_TJKC_001")
        assert tc1_before.remain == 0
        assert tc1_before.is_full is True

        rel_resp = await admin.post(
            "/_mock/release-seat",
            json={"teaching_class_id": "TC_TJKC_001", "seats": 2},
        )
        assert rel_resp.status_code == 200

        after_page = await client.query_courses(
            creds,
            student_code="2023100001",
            campus=profile.campus,
            batch_code=profile.batch_code,
            course_type=CourseType.RECOMMEND,
            query_content="CS101",
        )
        tc1_after = next(i for i in after_page.items if i.teaching_class_id == "TC_TJKC_001")
        assert tc1_after.remain == 2
        assert tc1_after.is_full is False

        # 3. POST /_mock/ghost-seat makes volunteer.do succeed without adding to courseResult.do
        ghost_resp = await admin.post(
            "/_mock/ghost-seat",
            json={"teaching_class_id": "TC_FANKC_001", "enabled": True},
        )
        assert ghost_resp.status_code == 200

        major_page = await client.query_courses(
            creds,
            student_code="2023100001",
            campus=profile.campus,
            batch_code=profile.batch_code,
            course_type=CourseType.MAJOR,
            query_content="SE301",
        )
        ghost_tc = next(i for i in major_page.items if i.teaching_class_id == "TC_FANKC_001")
        assert ghost_tc.remain >= 1

        ghost_code, _ = await client.submit_selection(
            creds,
            student_code="2023100001",
            campus=profile.campus,
            batch_code=profile.batch_code,
            teaching_class_id="TC_FANKC_001",
            course_type=CourseType.MAJOR,
        )
        assert ghost_code == "1"
        selected_after_ghost = await client.list_selected_courses(
            creds,
            student_code="2023100001",
            batch_code=profile.batch_code,
        )
        assert "TC_FANKC_001" not in {s.teaching_class_id for s in selected_after_ghost}

        # Disable ghost seat -> selection succeeds for real
        unghost_resp = await admin.post(
            "/_mock/ghost-seat",
            json={"teaching_class_id": "TC_FANKC_001", "enabled": False},
        )
        assert unghost_resp.status_code == 200
        real_code, _ = await client.submit_selection(
            creds,
            student_code="2023100001",
            campus=profile.campus,
            batch_code=profile.batch_code,
            teaching_class_id="TC_FANKC_001",
            course_type=CourseType.MAJOR,
        )
        assert real_code == "1"
        selected_after_real = await client.list_selected_courses(
            creds,
            student_code="2023100001",
            batch_code=profile.batch_code,
        )
        assert "TC_FANKC_001" in {s.teaching_class_id for s in selected_after_real}

        # 4. POST /_mock/set-select-error triggers custom business error once
        err_resp = await admin.post(
            "/_mock/set-select-error",
            json={"teaching_class_id": "TC_FAWKC_001", "msg": "学分超限"},
        )
        assert err_resp.status_code == 200
        err_code, err_msg = await client.submit_selection(
            creds,
            student_code="2023100001",
            campus=profile.campus,
            batch_code=profile.batch_code,
            teaching_class_id="TC_FAWKC_001",
            course_type=CourseType.CROSS_MAJOR,
        )
        assert err_code == "0"
        assert err_msg == "学分超限"

        # 5. POST /_mock/rate-limit returns WAF 403 for N calls, then recovers
        rl_resp = await admin.post("/_mock/rate-limit", json={"count": 2})
        assert rl_resp.status_code == 200
        for _ in range(2):
            with pytest.raises(RateLimitSignal) as rl_exc:
                await client.list_batches(creds)
            assert rl_exc.value.status_code == 403
        recovered_batches = await client.list_batches(creds)
        assert len(recovered_batches) >= 1

        # 6. POST /_mock/switch-batch updates active batch
        sw_resp = await admin.post(
            "/_mock/switch-batch",
            json={"batch_code": "2026-2027-1-ROUND3", "batch_name": "2026秋第三轮补退选"},
        )
        assert sw_resp.status_code == 200
        new_batches = await client.list_batches(creds)
        new_open = [b for b in new_batches if b.is_open]
        assert len(new_open) == 1
        assert new_open[0].code == "2026-2027-1-ROUND3"
        assert new_open[0].name == "2026秋第三轮补退选"

        # 7. POST /_mock/expire-session invalidates active session
        exp_resp = await admin.post("/_mock/expire-session")
        assert exp_resp.status_code == 200
        with pytest.raises(AuthExpiredSignal) as exp_exc:
            await client.list_batches(creds)
        assert exp_exc.value.generation == 2
    finally:
        await admin.aclose()
        await client.aclose()


async def test_waf_403_html_with_session_id_and_request_token_classifies_as_rate_limit() -> None:
    waf_html = (
        "<html><head><title>403 Forbidden</title></head>"
        "<body><h1>Request Blocked by WAF</h1>"
        "<p>Your session id 98a7b6c5 was denied. "
        "Please contact support with request token tk-waf-12345 "
        "(rule expired window; return to login portal later).</p>"
        "</body></html>"
    )
    assert YnuApiClient.is_auth_expired_response(403, "", waf_html, None) is False
    assert YnuApiClient.is_rate_limit_response(403, "", waf_html) is True

    # Explicit auth-expiry phrases on 403 and login/index.do Location still classify as auth expired
    for body in (
        "Session expired, please sign in again",
        "Error: token expired",
        "Invalid token supplied",
        "Login required to access this resource",
        "User not logged in",
        "当前会话失效，请重新登录",
    ):
        assert YnuApiClient.is_auth_expired_response(403, "", body, None) is True
        assert YnuApiClient.is_rate_limit_response(403, "", body) is False

    for location in (
        "https://xk.ynu.edu.cn/xsxkapp/*default/index.do",
        "/login",
    ):
        assert YnuApiClient.is_auth_expired_response(403, location, "", None) is True
        assert YnuApiClient.is_rate_limit_response(403, location, "") is False

    # End-to-end client raises RateLimitSignal(403) on WAF HTML page, never AuthExpiredSignal
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text=waf_html, headers={"Content-Type": "text/html"})

    client = YnuApiClient(
        base_url="https://xk.ynu.edu.cn",
        transport=httpx.MockTransport(handler),
    )
    creds = AuthContext(
        generation=9,
        token="tok-9",
        cookie_weu="weu-9",
        cookie_jsessionid="js-9",
    )
    try:
        with pytest.raises(RateLimitSignal) as rl_exc:
            await client.list_batches(creds)
        assert rl_exc.value.status_code == 403
    finally:
        await client.aclose()

    # _sanitize_detail still redacts raw and encoded secrets cleanly after variant deduplication
    redacted = _sanitize_detail(
        "err raw=abc123 enc=p%20w%21 plus=p+w%21",
        secrets=("abc123", "p w!"),
    )
    assert "abc123" not in redacted
    assert "p%20w%21" not in redacted
    assert "p+w%21" not in redacted
    assert redacted.count("[REDACTED]") == 3


async def test_retry_after_parsing_bounded_response_and_latency_observer() -> None:
    # 1. parse_retry_after handles integer seconds, HTTP-date, clamping, and invalid input
    assert parse_retry_after("45") == 45.0
    assert parse_retry_after("0") == 0.0
    assert parse_retry_after("-5") is None
    assert parse_retry_after("99999") == MAX_RETRY_AFTER_SEC
    assert parse_retry_after("not-a-date") is None
    assert parse_retry_after(None) is None

    future_http_date = formatdate(time.time() + 40.0, usegmt=True)
    parsed_date = parse_retry_after(future_http_date)
    assert parsed_date is not None
    assert 30.0 <= parsed_date <= 45.0

    # 2. HTTP 429 forwards parsed Retry-After on RateLimitSignal
    def rl_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="Too Many Requests", headers={"Retry-After": "45"})

    creds = AuthContext(
        generation=1,
        token="tok-1",
        cookie_weu="weu-1",
        cookie_jsessionid="js-1",
    )
    rl_client = YnuApiClient(
        base_url="https://xk.ynu.edu.cn",
        transport=httpx.MockTransport(rl_handler),
    )
    try:
        with pytest.raises(RateLimitSignal) as exc_info:
            await rl_client.list_batches(creds)
        assert exc_info.value.status_code == 429
        assert exc_info.value.retry_after_sec == 45.0
    finally:
        await rl_client.aclose()

    # 3. Oversized Content-Length and oversized streamed body without Content-Length fail fast
    class _ChunkedOverflowStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for _ in range(8):
                yield b"x" * 200

    def huge_cl_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Length": "9999999", "Content-Type": "application/json"},
            content=b"{}",
        )

    def huge_stream_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            stream=_ChunkedOverflowStream(),
        )

    bounded_cl_client = YnuApiClient(
        base_url="https://xk.ynu.edu.cn",
        transport=httpx.MockTransport(huge_cl_handler),
        max_response_bytes=1024,
    )
    bounded_stream_client = YnuApiClient(
        base_url="https://xk.ynu.edu.cn",
        transport=httpx.MockTransport(huge_stream_handler),
        max_response_bytes=1024,
    )
    try:
        with pytest.raises(YnuProtocolError, match="exceeded safe size limit"):
            await bounded_cl_client.list_batches(creds)
        with pytest.raises(YnuProtocolError, match="exceeded safe size limit"):
            await bounded_stream_client.list_batches(creds)
    finally:
        await bounded_cl_client.aclose()
        await bounded_stream_client.aclose()

    # 4. Latency observer receives positive millisecond samples and updates last_latency_ms
    samples: list[float] = []
    mock_app, _ = create_mock_ynu_app()
    obs_client = YnuApiClient(
        base_url="https://xk.ynu.edu.cn",
        transport=httpx.ASGITransport(app=mock_app),
    )
    obs_client.register_latency_observer(samples.append)
    try:
        assert obs_client.last_latency_ms is None
        await obs_client.probe_reachability()
        assert len(samples) == 1
        assert samples[0] >= 0.0
        assert obs_client.last_latency_ms == samples[0]
    finally:
        await obs_client.aclose()
