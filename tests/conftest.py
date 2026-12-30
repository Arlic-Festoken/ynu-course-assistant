from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from ynu_course_assistant.config import AppConfig
from ynu_course_assistant.storage.db import StateDB
from ynu_course_assistant.storage.session_store import SessionStore


@pytest.fixture
def tmp_data_dir(tmp_path: Path) -> Path:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


@pytest.fixture
def app_config(tmp_data_dir: Path) -> AppConfig:
    return AppConfig(data_dir=tmp_data_dir, mock=True)


@pytest.fixture
def state_db(tmp_data_dir: Path) -> Iterator[StateDB]:
    db = StateDB(tmp_data_dir / "state.db")
    db.init_schema()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def session_store(tmp_data_dir: Path) -> SessionStore:
    return SessionStore(tmp_data_dir / "session.json")
