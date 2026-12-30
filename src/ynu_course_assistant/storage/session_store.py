from __future__ import annotations

import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class StoredSession(BaseModel):
    """Persisted login session metadata/tokens; passwords are strictly forbidden."""

    model_config = ConfigDict(extra="forbid")

    student_code: str
    student_name: str = ""
    token: str = ""
    cookies: dict[str, str] = Field(default_factory=dict)
    batch_code: str | None = None
    batch_name: str | None = None
    base_url: str = ""
    saved_at: str = Field(default_factory=_utc_now_iso)
    verified_at: str | None = None


class SessionStore:
    """Atomic POSIX-0600 JSON store for StoredSession."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def save(self, session: StoredSession) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = session.model_dump_json(indent=2) + "\n"
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                if os.name == "posix":
                    os.chmod(tmp_path, 0o600)
                tmp_file.write(payload)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            if os.name == "posix":
                os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.path)
            if os.name == "posix":
                os.chmod(self.path, 0o600)
        except Exception:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            raise

    def load(self) -> StoredSession | None:
        if not self.path.exists():
            return None
        try:
            raw = self.path.read_text(encoding="utf-8")
            return StoredSession.model_validate_json(raw)
        except (OSError, UnicodeDecodeError, ValueError, ValidationError):
            return None

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)
