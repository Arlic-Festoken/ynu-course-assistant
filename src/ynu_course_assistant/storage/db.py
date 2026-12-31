from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import Any

from pydantic import BaseModel

_SENSITIVE_KEY_SUBSTRINGS = ("password", "passwd", "pwd", "passphrase")


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(token in lowered for token in _SENSITIVE_KEY_SUBSTRINGS)


def _redact_sensitive(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(k): "[REDACTED]" if _is_sensitive_key(str(k)) else _redact_sensitive(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_sensitive(item) for item in value]
    return value


class WatchStatus(StrEnum):
    """Lifecycle status of a watched teaching class."""

    WATCHING = "WATCHING"
    CONFIRMED = "CONFIRMED"
    RETIRED_BY_CONFLICT = "RETIRED_BY_CONFLICT"
    BLOCKED = "BLOCKED"
    STALE_BATCH = "STALE_BATCH"
    REMOVED = "REMOVED"


class WatchItemRecord(BaseModel):
    """Persisted record representing a watched course teaching class."""

    id: int
    batch_code: str
    teaching_class_id: str
    course_number: str
    course_name: str
    teacher_name: str
    course_type_code: str
    teaching_place: str
    credit: str
    conflict_group_id: str | None = None
    priority_order: int = 0
    status: WatchStatus
    last_remain: int | None = None
    last_capacity: int | None = None
    last_checked_at: str | None = None
    last_message: str = ""
    created_at: str
    confirmed_at: str | None = None


class AuditLogRecord(BaseModel):
    """Persisted structured audit log entry."""

    id: int
    ts: str
    level: str
    event_type: str
    teaching_class_id: str | None = None
    message: str
    details_json: str = "{}"


class StateDB:
    """Thread-safe SQLite WAL persistence layer for watch items, logs, and preferences."""

    _AUTO_PRUNE_EVERY: int = 100

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._log_write_count: int = 0

    def __enter__(self) -> StateDB:
        self.init_schema()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def _secure_db_files(self) -> None:
        if os.name != "posix" or str(self.db_path) == ":memory:":
            return
        candidates = (
            self.db_path,
            self.db_path.with_name(f"{self.db_path.name}-wal"),
            self.db_path.with_name(f"{self.db_path.name}-shm"),
        )
        for path in candidates:
            with contextlib.suppress(FileNotFoundError):
                os.chmod(path, 0o600)

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn

        is_memory = str(self.db_path) == ":memory:"
        if not is_memory:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            if os.name == "posix" and not self.db_path.exists():
                fd = os.open(self.db_path, os.O_CREAT | os.O_RDWR, 0o600)
                os.close(fd)
                os.chmod(self.db_path, 0o600)

        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-8000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        self._conn = conn
        self._secure_db_files()
        return conn

    def init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS watch_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_code TEXT NOT NULL,
                    teaching_class_id TEXT NOT NULL,
                    course_number TEXT NOT NULL DEFAULT '',
                    course_name TEXT NOT NULL DEFAULT '',
                    teacher_name TEXT NOT NULL DEFAULT '',
                    course_type_code TEXT NOT NULL DEFAULT '',
                    teaching_place TEXT NOT NULL DEFAULT '',
                    credit TEXT NOT NULL DEFAULT '',
                    conflict_group_id TEXT,
                    priority_order INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'WATCHING',
                    last_remain INTEGER,
                    last_capacity INTEGER,
                    last_checked_at TEXT,
                    last_message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    confirmed_at TEXT,
                    UNIQUE(batch_code, teaching_class_id)
                );

                CREATE INDEX IF NOT EXISTS idx_watch_items_status
                    ON watch_items(status);
                CREATE INDEX IF NOT EXISTS idx_watch_items_conflict_group
                    ON watch_items(conflict_group_id);
                CREATE INDEX IF NOT EXISTS idx_watch_items_batch_code
                    ON watch_items(batch_code);

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    level TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    teaching_class_id TEXT,
                    message TEXT NOT NULL,
                    details_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE INDEX IF NOT EXISTS idx_audit_logs_ts
                    ON audit_logs(ts);
                CREATE INDEX IF NOT EXISTS idx_audit_logs_level
                    ON audit_logs(level);

                CREATE TABLE IF NOT EXISTS app_preferences (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.commit()
            # Idempotent migration for pre-existing DBs created before priority_order
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(watch_items)").fetchall()
            }
            if "priority_order" not in cols:
                with conn:
                    conn.execute(
                        "ALTER TABLE watch_items "
                        "ADD COLUMN priority_order INTEGER NOT NULL DEFAULT 0"
                    )
                    conn.execute("UPDATE watch_items SET priority_order = id")
            with conn:
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_watch_items_priority "
                    "ON watch_items(priority_order, id)"
                )
            self._secure_db_files()

    @staticmethod
    def _row_to_watch_item(row: sqlite3.Row) -> WatchItemRecord:
        return WatchItemRecord(
            id=int(row["id"]),
            batch_code=str(row["batch_code"]),
            teaching_class_id=str(row["teaching_class_id"]),
            course_number=str(row["course_number"]),
            course_name=str(row["course_name"]),
            teacher_name=str(row["teacher_name"]),
            course_type_code=str(row["course_type_code"]),
            teaching_place=str(row["teaching_place"]),
            credit=str(row["credit"]),
            conflict_group_id=(
                str(row["conflict_group_id"]) if row["conflict_group_id"] is not None else None
            ),
            priority_order=int(row["priority_order"]),
            status=WatchStatus(str(row["status"])),
            last_remain=int(row["last_remain"]) if row["last_remain"] is not None else None,
            last_capacity=int(row["last_capacity"]) if row["last_capacity"] is not None else None,
            last_checked_at=(
                str(row["last_checked_at"]) if row["last_checked_at"] is not None else None
            ),
            last_message=str(row["last_message"]),
            created_at=str(row["created_at"]),
            confirmed_at=str(row["confirmed_at"]) if row["confirmed_at"] is not None else None,
        )

    @staticmethod
    def _row_to_audit_log(row: sqlite3.Row) -> AuditLogRecord:
        return AuditLogRecord(
            id=int(row["id"]),
            ts=str(row["ts"]),
            level=str(row["level"]),
            event_type=str(row["event_type"]),
            teaching_class_id=(
                str(row["teaching_class_id"]) if row["teaching_class_id"] is not None else None
            ),
            message=str(row["message"]),
            details_json=str(row["details_json"]),
        )

    def upsert_watch_item(
        self,
        batch_code: str,
        teaching_class_id: str,
        course_number: str = "",
        course_name: str = "",
        teacher_name: str = "",
        course_type_code: str = "",
        teaching_place: str = "",
        credit: str = "",
        conflict_group_id: str | None = None,
        status: WatchStatus = WatchStatus.WATCHING,
        last_remain: int | None = None,
        last_capacity: int | None = None,
        last_message: str = "",
    ) -> WatchItemRecord:
        now = _utc_now_iso()
        initial_confirmed_at = now if status == WatchStatus.CONFIRMED else None
        with self._lock:
            conn = self._connect()
            with conn:
                conn.execute(
                    """
                    INSERT INTO watch_items (
                        batch_code,
                        teaching_class_id,
                        course_number,
                        course_name,
                        teacher_name,
                        course_type_code,
                        teaching_place,
                        credit,
                        conflict_group_id,
                        priority_order,
                        status,
                        last_remain,
                        last_capacity,
                        last_checked_at,
                        last_message,
                        created_at,
                        confirmed_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        COALESCE((SELECT MAX(priority_order) + 1 FROM watch_items), 0),
                        ?, ?, ?, NULL, ?, ?, ?
                    )
                    ON CONFLICT(batch_code, teaching_class_id) DO UPDATE SET
                        course_number = excluded.course_number,
                        course_name = excluded.course_name,
                        teacher_name = excluded.teacher_name,
                        course_type_code = excluded.course_type_code,
                        teaching_place = excluded.teaching_place,
                        credit = excluded.credit,
                        conflict_group_id = excluded.conflict_group_id,
                        status = CASE
                            WHEN watch_items.status = 'REMOVED' THEN excluded.status
                            ELSE watch_items.status
                        END,
                        last_remain = COALESCE(excluded.last_remain, watch_items.last_remain),
                        last_capacity = COALESCE(excluded.last_capacity, watch_items.last_capacity),
                        last_message = CASE
                            WHEN watch_items.status = 'REMOVED' THEN excluded.last_message
                            WHEN excluded.last_message != '' THEN excluded.last_message
                            ELSE watch_items.last_message
                        END,
                        confirmed_at = CASE
                            WHEN watch_items.status = 'REMOVED' THEN excluded.confirmed_at
                            ELSE watch_items.confirmed_at
                        END
                    """,
                    (
                        batch_code,
                        teaching_class_id,
                        course_number,
                        course_name,
                        teacher_name,
                        course_type_code,
                        teaching_place,
                        credit,
                        conflict_group_id,
                        status.value,
                        last_remain,
                        last_capacity,
                        last_message,
                        now,
                        initial_confirmed_at,
                    ),
                )
                row = conn.execute(
                    """
                    SELECT * FROM watch_items
                    WHERE batch_code = ? AND teaching_class_id = ?
                    """,
                    (batch_code, teaching_class_id),
                ).fetchone()
            assert row is not None
            return self._row_to_watch_item(row)

    def list_watch_items(self, include_removed: bool = False) -> list[WatchItemRecord]:
        with self._lock:
            conn = self._connect()
            if include_removed:
                rows = conn.execute(
                    "SELECT * FROM watch_items ORDER BY priority_order ASC, id ASC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM watch_items WHERE status != ? "
                    "ORDER BY priority_order ASC, id ASC",
                    (WatchStatus.REMOVED.value,),
                ).fetchall()
            return [self._row_to_watch_item(row) for row in rows]

    def count_active_watching(self, batch_code: str | None = None) -> int:
        with self._lock:
            conn = self._connect()
            if batch_code:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM watch_items WHERE status = ? AND batch_code = ?",
                    (WatchStatus.WATCHING.value, batch_code),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM watch_items WHERE status = ?",
                    (WatchStatus.WATCHING.value,),
                ).fetchone()
            return int(row["cnt"]) if row is not None else 0

    def reorder_watch_items(self, ordered_ids: list[int]) -> list[WatchItemRecord]:
        """Update watch_items priority_order according to the provided ID ordering."""
        with self._lock:
            conn = self._connect()
            seen: set[int] = set()
            unique_ids: list[int] = []
            for item_id in ordered_ids:
                if item_id not in seen:
                    seen.add(item_id)
                    unique_ids.append(item_id)

            existing_rows = conn.execute(
                "SELECT id FROM watch_items ORDER BY priority_order ASC, id ASC"
            ).fetchall()
            existing_ids = [int(r["id"]) for r in existing_rows]
            existing_set = set(existing_ids)

            final_order = [i for i in unique_ids if i in existing_set]
            final_order.extend(i for i in existing_ids if i not in seen)

            with conn:
                for pos, item_id in enumerate(final_order):
                    conn.execute(
                        "UPDATE watch_items SET priority_order = ? WHERE id = ?",
                        (pos, item_id),
                    )
            return self.list_watch_items(include_removed=False)

    def update_watch_conflict_group(
        self,
        item_id: int,
        conflict_group_id: str | None,
    ) -> WatchItemRecord | None:
        """Update conflict_group_id for an existing watch item."""
        cleaned = conflict_group_id.strip() if conflict_group_id else None
        cleaned = cleaned or None
        with self._lock:
            conn = self._connect()
            with conn:
                cur = conn.execute(
                    "UPDATE watch_items SET conflict_group_id = ? WHERE id = ?",
                    (cleaned, item_id),
                )
            if cur.rowcount == 0:
                return None
            return self.get_watch_item(item_id)

    def clear_inactive_watch_items(self) -> int:
        """Mark BLOCKED, RETIRED_BY_CONFLICT, and STALE_BATCH items as REMOVED."""
        inactive_statuses = (
            WatchStatus.BLOCKED.value,
            WatchStatus.RETIRED_BY_CONFLICT.value,
            WatchStatus.STALE_BATCH.value,
        )
        with self._lock:
            conn = self._connect()
            with conn:
                cur = conn.execute(
                    """
                    UPDATE watch_items
                    SET status = ?
                    WHERE status IN (?, ?, ?)
                    """,
                    (WatchStatus.REMOVED.value, *inactive_statuses),
                )
            return int(cur.rowcount)

    def get_watch_item(self, item_id: int) -> WatchItemRecord | None:
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT * FROM watch_items WHERE id = ?",
                (item_id,),
            ).fetchone()
            return self._row_to_watch_item(row) if row is not None else None

    def get_watch_item_by_key(
        self,
        batch_code: str,
        teaching_class_id: str,
    ) -> WatchItemRecord | None:
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                """
                SELECT * FROM watch_items
                WHERE batch_code = ? AND teaching_class_id = ?
                """,
                (batch_code, teaching_class_id),
            ).fetchone()
            return self._row_to_watch_item(row) if row is not None else None

    def update_watch_status(
        self,
        item_id: int,
        status: WatchStatus,
        message: str = "",
        remain: int | None = None,
        capacity: int | None = None,
        confirmed_at: str | None = None,
    ) -> None:
        now = _utc_now_iso()
        with self._lock:
            conn = self._connect()
            with conn:
                if confirmed_at is not None:
                    conn.execute(
                        """
                        UPDATE watch_items
                        SET status = ?,
                            last_message = ?,
                            last_remain = COALESCE(?, last_remain),
                            last_capacity = COALESCE(?, last_capacity),
                            last_checked_at = ?,
                            confirmed_at = ?
                        WHERE id = ?
                        """,
                        (status.value, message, remain, capacity, now, confirmed_at, item_id),
                    )
                elif status == WatchStatus.CONFIRMED:
                    conn.execute(
                        """
                        UPDATE watch_items
                        SET status = ?,
                            last_message = ?,
                            last_remain = COALESCE(?, last_remain),
                            last_capacity = COALESCE(?, last_capacity),
                            last_checked_at = ?,
                            confirmed_at = COALESCE(confirmed_at, ?)
                        WHERE id = ?
                        """,
                        (status.value, message, remain, capacity, now, now, item_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE watch_items
                        SET status = ?,
                            last_message = ?,
                            last_remain = COALESCE(?, last_remain),
                            last_capacity = COALESCE(?, last_capacity),
                            last_checked_at = ?
                        WHERE id = ?
                        """,
                        (status.value, message, remain, capacity, now, item_id),
                    )

    def mark_batch_mismatch(self, active_batch_code: str) -> int:
        now = _utc_now_iso()
        msg = f"Batch mismatch: active batch is {active_batch_code}"
        with self._lock:
            conn = self._connect()
            with conn:
                cursor = conn.execute(
                    """
                    UPDATE watch_items
                    SET status = ?,
                        last_checked_at = ?,
                        last_message = ?
                    WHERE status = ?
                      AND batch_code != ?
                    """,
                    (
                        WatchStatus.STALE_BATCH.value,
                        now,
                        msg,
                        WatchStatus.WATCHING.value,
                        active_batch_code,
                    ),
                )
            return int(cursor.rowcount)

    def retire_conflict_group(self, conflict_group_id: str, winner_item_id: int) -> list[int]:
        if not conflict_group_id:
            return []
        now = _utc_now_iso()
        msg = f"Retired by conflict group {conflict_group_id} (winner #{winner_item_id})"
        with self._lock:
            conn = self._connect()
            with conn:
                rows = conn.execute(
                    """
                    SELECT id FROM watch_items
                    WHERE conflict_group_id = ?
                      AND id != ?
                      AND status = ?
                    ORDER BY id ASC
                    """,
                    (conflict_group_id, winner_item_id, WatchStatus.WATCHING.value),
                ).fetchall()
                retired_ids = [int(row["id"]) for row in rows]
                if not retired_ids:
                    return []

                placeholders = ",".join("?" for _ in retired_ids)
                conn.execute(
                    f"""
                    UPDATE watch_items
                    SET status = ?,
                        last_checked_at = ?,
                        last_message = ?
                    WHERE id IN ({placeholders})
                    """,
                    [WatchStatus.RETIRED_BY_CONFLICT.value, now, msg, *retired_ids],
                )
            return retired_ids

    def append_log(
        self,
        level: str,
        event_type: str,
        message: str,
        teaching_class_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> AuditLogRecord:
        now = _utc_now_iso()
        normalized_level = level.strip().upper() or "INFO"
        safe_details = _redact_sensitive(details) if details is not None else {}
        details_json = json.dumps(safe_details, ensure_ascii=False, sort_keys=True, default=str)
        with self._lock:
            conn = self._connect()
            with conn:
                cursor = conn.execute(
                    """
                    INSERT INTO audit_logs (
                        ts, level, event_type, teaching_class_id, message, details_json
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (now, normalized_level, event_type, teaching_class_id, message, details_json),
                )
            row_id = cursor.lastrowid
            assert row_id is not None
            self._log_write_count += 1
            if self._log_write_count % self._AUTO_PRUNE_EVERY == 0:
                self.prune_logs()
            return AuditLogRecord(
                id=int(row_id),
                ts=now,
                level=normalized_level,
                event_type=event_type,
                teaching_class_id=teaching_class_id,
                message=message,
                details_json=details_json,
            )

    def list_logs(self, limit: int = 200, level: str | None = None) -> list[AuditLogRecord]:
        if limit <= 0:
            return []
        with self._lock:
            conn = self._connect()
            if level is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM audit_logs
                    WHERE level = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (level.strip().upper(), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM audit_logs
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [self._row_to_audit_log(row) for row in rows]

    def prune_logs(self, max_rows: int = 2000, max_days: int = 7) -> int:
        deleted = 0
        with self._lock:
            conn = self._connect()
            with conn:
                if max_days >= 0:
                    cutoff = (datetime.now(UTC) - timedelta(days=max_days)).isoformat()
                    cur_age = conn.execute("DELETE FROM audit_logs WHERE ts < ?", (cutoff,))
                    deleted += int(cur_age.rowcount)

                if max_rows <= 0:
                    cur_rows = conn.execute("DELETE FROM audit_logs")
                else:
                    cur_rows = conn.execute(
                        """
                        DELETE FROM audit_logs
                        WHERE id NOT IN (
                            SELECT id FROM audit_logs ORDER BY id DESC LIMIT ?
                        )
                        """,
                        (max_rows,),
                    )
                deleted += int(cur_rows.rowcount)
        return deleted

    def get_pref(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT value FROM app_preferences WHERE key = ?",
                (key,),
            ).fetchone()
            return str(row["value"]) if row is not None else default

    def set_pref(self, key: str, value: str) -> None:
        if _is_sensitive_key(key):
            raise ValueError(f"Refusing to persist sensitive preference key: {key!r}")
        now = _utc_now_iso()
        with self._lock:
            conn = self._connect()
            with conn:
                conn.execute(
                    """
                    INSERT INTO app_preferences (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (key, value, now),
                )

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
