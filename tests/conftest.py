from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from ynu_course_assistant.config import AppConfig
from ynu_course_assistant.storage.db import StateDB
from ynu_course_assistant.storage.session_store import SessionStore


@pytest.fixture
def clean_ynu_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isolate config tests from shell YNU_ASSIST_* env vars and local .env files."""
    for key in list(os.environ):
        if key.upper().startswith("YNU_ASSIST_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def tmp_data_dir(tmp_path: Path) -> Path:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


@pytest.fixture
def app_config(clean_ynu_env: None, tmp_data_dir: Path) -> AppConfig:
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
