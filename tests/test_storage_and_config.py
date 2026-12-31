from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from ynu_course_assistant.config import AppConfig
from ynu_course_assistant.storage.db import StateDB, WatchStatus
from ynu_course_assistant.storage.session_store import SessionStore, StoredSession


def test_config_enforces_safe_rate_bounds(clean_ynu_env: None, tmp_path: Path) -> None:
    # Valid defaults pass (isolated from .env and shell env)
    cfg = AppConfig(data_dir=tmp_path / "data")
    assert cfg.poll_interval_min_sec == 10.0
    assert cfg.poll_interval_max_sec == 18.0
    assert cfg.min_request_gap_sec == 2.0
    assert cfg.host == "127.0.0.1"
    assert cfg.port == 8765
    assert cfg.lan is False
    assert cfg.lan_readonly is False
    assert cfg.mock is False
    assert cfg.heartbeat_interval_sec == 60.0
    assert cfg.verify_tls is True

    # Boundary values pass
    low = AppConfig(
        data_dir=tmp_path / "data",
        poll_interval_min_sec=5.0,
        poll_interval_max_sec=5.0,
        min_request_gap_sec=2.0,
    )
    assert low.poll_interval_min_sec == 5.0
    assert low.poll_interval_max_sec == 5.0

    high = AppConfig(
        data_dir=tmp_path / "data",
        poll_interval_min_sec=120.0,
        poll_interval_max_sec=300.0,
        min_request_gap_sec=2.0,
    )
    assert high.poll_interval_min_sec == 120.0
    assert high.poll_interval_max_sec == 300.0

    # lan_readonly=True automatically enables lan=True
    ro_cfg = AppConfig(data_dir=tmp_path / "data", lan_readonly=True)
    assert ro_cfg.lan_readonly is True
    assert ro_cfg.lan is True

    # poll_interval_min_sec < 5.0 fails
    with pytest.raises(ValidationError):
        AppConfig(data_dir=tmp_path / "data", poll_interval_min_sec=4.9)

    # poll_interval_min_sec > 120.0 fails
    with pytest.raises(ValidationError):
        AppConfig(
            data_dir=tmp_path / "data",
            poll_interval_min_sec=120.1,
            poll_interval_max_sec=200.0,
        )

    # poll_interval_max_sec < poll_interval_min_sec fails
    with pytest.raises(ValidationError):
        AppConfig(
            data_dir=tmp_path / "data",
            poll_interval_min_sec=15.0,
            poll_interval_max_sec=14.9,
        )

    # poll_interval_max_sec > 300.0 fails
    with pytest.raises(ValidationError):
        AppConfig(
            data_dir=tmp_path / "data",
            poll_interval_min_sec=10.0,
            poll_interval_max_sec=300.1,
        )

    # min_request_gap_sec < 2.0 fails
    with pytest.raises(ValidationError):
        AppConfig(data_dir=tmp_path / "data", min_request_gap_sec=1.9)

    # Trailing slash normalized; invalid scheme, missing host, query, and fragment rejected
    trimmed = AppConfig(
        data_dir=tmp_path / "data",
        base_url="https://xk.ynu.edu.cn/",
    )
    assert trimmed.base_url == "https://xk.ynu.edu.cn"

    for bad_url in (
        "ftp://xk.ynu.edu.cn",
        "https://:8080",
        "https://xk.ynu.edu.cn?a=1",
        "https://xk.ynu.edu.cn#frag",
    ):
        with pytest.raises(ValidationError):
            AppConfig(data_dir=tmp_path / "data", base_url=bad_url)


def test_config_loads_and_validates_env_vars(
    clean_ynu_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("YNU_ASSIST_BASE_URL", "https://xk.example.edu.cn/")
    monkeypatch.setenv("YNU_ASSIST_PORT", "9001")
    monkeypatch.setenv("YNU_ASSIST_LAN_READONLY", "true")
    monkeypatch.setenv("YNU_ASSIST_POLL_INTERVAL_MIN_SEC", "12.5")
    monkeypatch.setenv("YNU_ASSIST_POLL_INTERVAL_MAX_SEC", "25.0")
    monkeypatch.setenv("YNU_ASSIST_MIN_REQUEST_GAP_SEC", "3.0")
    monkeypatch.setenv("YNU_ASSIST_DATA_DIR", str(tmp_path / "env-data"))

    cfg = AppConfig()
    assert cfg.base_url == "https://xk.example.edu.cn"
    assert cfg.port == 9001
    assert cfg.lan_readonly is True
    assert cfg.lan is True
    assert cfg.poll_interval_min_sec == 12.5
    assert cfg.poll_interval_max_sec == 25.0
    assert cfg.min_request_gap_sec == 3.0
    assert cfg.data_dir == tmp_path / "env-data"

    # Invalid rate bound via env var is still rejected
    monkeypatch.setenv("YNU_ASSIST_MIN_REQUEST_GAP_SEC", "1.0")
    with pytest.raises(ValidationError):
        AppConfig()


def test_db_watch_items_batch_mismatch_and_conflict_retirement(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    db = StateDB(db_path)
    db.init_schema()
    try:
        # Verify POSIX 0600 permissions and WAL mode
        if os.name == "posix":
            assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
        with contextlib.closing(sqlite3.connect(db_path)) as check_conn:
            journal_mode = check_conn.execute("PRAGMA journal_mode").fetchone()[0]
            assert str(journal_mode).lower() == "wal"

        first = db.upsert_watch_item(
            batch_code="batch-new",
            teaching_class_id="tc-001",
            course_number="CS101",
            course_name="Algorithms",
            teacher_name="Prof. Li",
            course_type_code="TJKC",
            teaching_place="Mon 1-2",
            credit="3.0",
            conflict_group_id="grp-1",
        )
        second = db.upsert_watch_item(
            batch_code="batch-new",
            teaching_class_id="tc-002",
            course_number="CS101",
            course_name="Algorithms",
            teacher_name="Prof. Wang",
            course_type_code="TJKC",
            teaching_place="Mon 1-2",
            credit="3.0",
            conflict_group_id="grp-1",
        )
        older_watching = db.upsert_watch_item(
            batch_code="batch-old",
            teaching_class_id="tc-old-1",
            course_number="MA101",
            course_name="Calculus",
            teacher_name="Prof. Zhang",
            course_type_code="TJKC",
            teaching_place="Tue 3-4",
            credit="4.0",
            conflict_group_id=None,
        )
        older_confirmed = db.upsert_watch_item(
            batch_code="batch-old",
            teaching_class_id="tc-old-2",
            course_number="PH101",
            course_name="Physics",
            teacher_name="Prof. Zhao",
            course_type_code="TJKC",
            teaching_place="Wed 3-4",
            credit="3.0",
            conflict_group_id=None,
        )
        db.update_watch_status(
            older_confirmed.id,
            WatchStatus.CONFIRMED,
            message="Selected",
            remain=0,
            capacity=60,
        )

        # Deduplication on (batch_code, teaching_class_id) updates fields in place
        first_updated = db.upsert_watch_item(
            batch_code="batch-new",
            teaching_class_id="tc-001",
            course_number="CS101",
            course_name="Algorithms (Honors)",
            teacher_name="Prof. Li",
            course_type_code="TJKC",
            teaching_place="Mon 1-2",
            credit="3.0",
            conflict_group_id="grp-1",
        )
        assert first_updated.id == first.id
        assert first_updated.course_name == "Algorithms (Honors)"

        # mark_batch_mismatch marks ONLY older-batch WATCHING items as STALE_BATCH
        stale_count = db.mark_batch_mismatch("batch-new")
        assert stale_count == 1

        reloaded_old_watching = db.get_watch_item(older_watching.id)
        assert reloaded_old_watching is not None
        assert reloaded_old_watching.status == WatchStatus.STALE_BATCH

        reloaded_old_confirmed = db.get_watch_item(older_confirmed.id)
        assert reloaded_old_confirmed is not None
        assert reloaded_old_confirmed.status == WatchStatus.CONFIRMED
        assert reloaded_old_confirmed.confirmed_at is not None

        # retire_conflict_group retires sibling only and leaves winner untouched
        retired_ids = db.retire_conflict_group("grp-1", winner_item_id=first.id)
        assert retired_ids == [second.id]

        reloaded_first = db.get_watch_item(first.id)
        reloaded_second = db.get_watch_item(second.id)
        assert reloaded_first is not None
        assert reloaded_second is not None
        assert reloaded_first.status == WatchStatus.WATCHING
        assert reloaded_second.status == WatchStatus.RETIRED_BY_CONFLICT

        # REMOVED exclusion and revival on re-upsert
        db.update_watch_status(first.id, WatchStatus.REMOVED, message="User removed")
        active_ids = {item.id for item in db.list_watch_items(include_removed=False)}
        all_ids = {item.id for item in db.list_watch_items(include_removed=True)}
        assert first.id not in active_ids
        assert first.id in all_ids

        revived = db.upsert_watch_item(
            batch_code="batch-new",
            teaching_class_id="tc-001",
            course_number="CS101",
            course_name="Algorithms (Honors)",
            teacher_name="Prof. Li",
            course_type_code="TJKC",
            teaching_place="Mon 1-2",
            credit="3.0",
            conflict_group_id="grp-2",
        )
        assert revived.id == first.id
        assert revived.status == WatchStatus.WATCHING
        assert revived.conflict_group_id == "grp-2"
    finally:
        db.close()


def test_db_audit_logs_prune(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.db")
    db.init_schema()
    try:
        log1 = db.append_log("INFO", "START", "msg 1")
        log2 = db.append_log("WARNING", "POLL", "msg 2", teaching_class_id="tc-1")
        log3 = db.append_log(
            "ERROR",
            "SUBMIT",
            "msg 3",
            teaching_class_id="tc-1",
            details={"code": 500},
        )
        log4 = db.append_log("INFO", "POLL", "msg 4")
        log5 = db.append_log("ERROR", "AUTH", "msg 5")

        # Filter by level returns newest first
        errors = db.list_logs(limit=20, level="ERROR")
        assert [row.id for row in errors] == [log5.id, log3.id]

        # Prune to max 3 rows retains newest 3
        removed = db.prune_logs(max_rows=3, max_days=7)
        assert removed == 2
        remaining = db.list_logs(limit=20)
        assert [row.id for row in remaining] == [log5.id, log4.id, log3.id]
        assert log1.id not in {row.id for row in remaining}
        assert log2.id not in {row.id for row in remaining}

        # Age-based pruning removes rows older than max_days
        old_ts = (datetime.now(UTC) - timedelta(days=10)).isoformat()
        with contextlib.closing(sqlite3.connect(tmp_path / "state.db")) as conn, conn:
            conn.execute(
                """
                INSERT INTO audit_logs (
                    ts, level, event_type, teaching_class_id, message, details_json
                )
                VALUES (?, 'INFO', 'OLD', NULL, 'ancient', '{}')
                """,
                (old_ts,),
            )
        aged_removed = db.prune_logs(max_rows=2000, max_days=7)
        assert aged_removed == 1

        # Preferences get/set
        assert db.get_pref("active_batch") is None
        assert db.get_pref("active_batch", "default-val") == "default-val"
        db.set_pref("active_batch", "2026-fall")
        assert db.get_pref("active_batch") == "2026-fall"
        db.set_pref("active_batch", "2027-spring")
        assert db.get_pref("active_batch") == "2027-spring"
    finally:
        db.close()


def test_db_no_password_persistence_and_serialization(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.db")
    db.init_schema()
    try:
        sample_path = tmp_path / "artifact.txt"
        record = db.append_log(
            "ERROR",
            "LOGIN",
            "login failed",
            details={
                "password": "must-not-be-stored",
                "login_pwd": "secret-login-pwd",
                "user_pwd": "secret-user-pwd",
                "args": ({"stu_pwd": "secret-tuple-pwd", "passphrase": "secret-phrase"},),
                "path": sample_path,
            },
        )
        for secret in (
            "must-not-be-stored",
            "secret-login-pwd",
            "secret-user-pwd",
            "secret-tuple-pwd",
            "secret-phrase",
        ):
            assert secret not in record.details_json

        parsed_details = json.loads(record.details_json)
        assert parsed_details["password"] == "[REDACTED]"
        assert parsed_details["login_pwd"] == "[REDACTED]"
        assert parsed_details["user_pwd"] == "[REDACTED]"
        assert parsed_details["args"] == [
            {"stu_pwd": "[REDACTED]", "passphrase": "[REDACTED]"}
        ]
        assert parsed_details["path"] == str(sample_path)

        for bad_key in ("password", "login_pwd", "user_passwd", "account_passphrase"):
            with pytest.raises(ValueError):
                db.set_pref(bad_key, "plain-secret")
            assert db.get_pref(bad_key) is None
    finally:
        db.close()


def test_db_rolls_back_failed_write_transactions(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.db")
    db.init_schema()
    try:
        conn = db._connect()
        old_ts = (datetime.now(UTC) - timedelta(days=10)).isoformat()
        with conn:
            conn.execute(
                """
                INSERT INTO audit_logs (
                    ts, level, event_type, teaching_class_id, message, details_json
                )
                VALUES (?, 'INFO', 'OLD', NULL, 'ancient', '{}')
                """,
                (old_ts,),
            )
        log_a = db.append_log("INFO", "KEEP", "row a")
        log_b = db.append_log("INFO", "KEEP", "row b")

        # Abort on the second DELETE in prune_logs (row-cap deletion of log_a)
        # while allowing the first DELETE (age-based deletion of OLD) to run.
        with conn:
            conn.execute(
                f"""
                CREATE TRIGGER abort_second_delete
                BEFORE DELETE ON audit_logs
                WHEN OLD.id = {log_a.id}
                BEGIN
                    SELECT RAISE(ABORT, 'forced multi-statement failure');
                END;
                """
            )

        with pytest.raises(sqlite3.IntegrityError, match="forced multi-statement failure"):
            db.prune_logs(max_rows=1, max_days=7)

        # Entire multi-statement transaction rolled back: OLD row still exists
        assert conn.in_transaction is False
        rows = db.list_logs(limit=10)
        assert len(rows) == 3
        assert any(row.event_type == "OLD" for row in rows)
        assert {log_a.id, log_b.id}.issubset({row.id for row in rows})

        # Connection remains clean for subsequent writes
        db.set_pref("healthy_key", "ok")
        assert db.get_pref("healthy_key") == "ok"
    finally:
        db.close()


def test_session_store_0600_and_no_password_and_corrupt_recovery(tmp_path: Path) -> None:
    session_path = tmp_path / "session.json"
    store = SessionStore(session_path)

    assert store.load() is None

    session = StoredSession(
        student_code="20231000001",
        student_name="Test Student",
        token="tok-abc-123",
        cookies={"JSESSIONID": "sess-xyz", "_WEU": "weu-val"},
        batch_code="batch-2026",
        batch_name="2026 Fall Main",
    )
    store.save(session)

    assert session_path.exists()
    if os.name == "posix":
        assert (session_path.stat().st_mode & 0o777) == 0o600

    loaded = store.load()
    assert loaded is not None
    assert loaded.student_code == "20231000001"
    assert loaded.token == "tok-abc-123"
    assert loaded.cookies == {"JSESSIONID": "sess-xyz", "_WEU": "weu-val"}
    assert loaded.batch_code == "batch-2026"

    # Passing extra password field raises ValidationError (extra="forbid")
    with pytest.raises(ValidationError):
        StoredSession(
            student_code="20231000001",
            token="tok",
            password="super-secret-password",  # type: ignore[call-arg]
        )

    # Corrupt JSON returns None cleanly without raising
    session_path.write_text("{corrupt json", encoding="utf-8")
    assert store.load() is None

    # Valid JSON with forbidden extra field also recovers cleanly to None
    session_path.write_text(
        json.dumps({"student_code": "20231000001", "password": "oops"}),
        encoding="utf-8",
    )
    assert store.load() is None

    # clear() removes file and is idempotent
    store.clear()
    assert not session_path.exists()
    store.clear()


def test_conftest_fixtures_work(
    app_config: AppConfig,
    state_db: StateDB,
    session_store: SessionStore,
) -> None:
    assert app_config.mock is True
    assert app_config.db_path == state_db.db_path
    assert app_config.session_path == session_store.path

    state_db.set_pref("k", "v")
    assert state_db.get_pref("k") == "v"

    session_store.save(StoredSession(student_code="20231000002", token="tok-2"))
    loaded = session_store.load()
    assert loaded is not None
    assert loaded.student_code == "20231000002"


def test_db_priority_reorder_update_group_cleanup_and_auto_prune(tmp_path: Path) -> None:
    # 1. Verify idempotent migration adds priority_order to a legacy watch_items schema
    legacy_db_path = tmp_path / "legacy.db"
    with contextlib.closing(sqlite3.connect(legacy_db_path)) as conn, conn:
        conn.execute(
            """
            CREATE TABLE watch_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_code TEXT NOT NULL,
                teaching_class_id TEXT NOT NULL,
                course_number TEXT NOT NULL DEFAULT '',
                course_name TEXT NOT NULL,
                teacher_name TEXT NOT NULL DEFAULT '',
                course_type_code TEXT NOT NULL,
                teaching_place TEXT NOT NULL DEFAULT '',
                credit TEXT NOT NULL DEFAULT '',
                conflict_group_id TEXT,
                status TEXT NOT NULL DEFAULT 'WATCHING',
                last_remain INTEGER,
                last_capacity INTEGER,
                last_checked_at TEXT,
                last_message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                confirmed_at TEXT,
                UNIQUE(batch_code, teaching_class_id)
            )
            """
        )

    db = StateDB(legacy_db_path)
    db.init_schema()
    try:
        item_a = db.upsert_watch_item(
            batch_code="B1",
            teaching_class_id="TC_1",
            course_name="课程A",
            course_type_code="XGXK",
        )
        item_b = db.upsert_watch_item(
            batch_code="B1",
            teaching_class_id="TC_2",
            course_name="课程B",
            course_type_code="XGXK",
        )
        item_c = db.upsert_watch_item(
            batch_code="B1",
            teaching_class_id="TC_3",
            course_name="课程C",
            course_type_code="XGXK",
        )
        assert db.count_active_watching("B1") == 3
        assert [it.id for it in db.list_watch_items()] == [item_a.id, item_b.id, item_c.id]

        # Reorder reverses priority cleanly
        reordered = db.reorder_watch_items([item_c.id, item_a.id, item_b.id])
        assert [it.id for it in reordered] == [item_c.id, item_a.id, item_b.id]

        # Update & clear conflict group
        updated = db.update_watch_conflict_group(item_a.id, "周一晚组")
        assert updated is not None
        assert updated.conflict_group_id == "周一晚组"
        cleared = db.update_watch_conflict_group(item_a.id, "   ")
        assert cleared is not None
        assert cleared.conflict_group_id is None

        # Mark item_b BLOCKED and item_c CONFIRMED; cleanup removes inactive non-confirmed items
        db.update_watch_status(item_b.id, WatchStatus.BLOCKED, message="容量已满不可选")
        db.update_watch_status(item_c.id, WatchStatus.CONFIRMED, message="已核实")
        assert db.count_active_watching("B1") == 1

        removed = db.clear_inactive_watch_items()
        assert removed == 1
        remaining_ids = {it.id for it in db.list_watch_items()}
        assert remaining_ids == {item_a.id, item_c.id}

        # Automatic log pruning fires at 100 writes and removes ancient logs
        old_ts = (datetime.now(UTC) - timedelta(days=10)).isoformat()
        with contextlib.closing(sqlite3.connect(legacy_db_path)) as conn, conn:
            conn.execute(
                """
                INSERT INTO audit_logs (
                    ts, level, event_type, teaching_class_id, message, details_json
                )
                VALUES (?, 'INFO', 'EXPIRED_ROW', NULL, 'old', '{}')
                """,
                (old_ts,),
            )
        for i in range(100):
            db.append_log("INFO", "TICK", f"msg-{i}")
        recent = db.list_logs(limit=200)
        assert not any(row.event_type == "EXPIRED_ROW" for row in recent)
    finally:
        db.close()
