from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppConfig(BaseSettings):
    """Validated runtime configuration for YNU Course Assistant."""

    model_config = SettingsConfigDict(
        env_prefix="YNU_ASSIST_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    base_url: str = "https://xk.ynu.edu.cn"
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)
    lan: bool = False
    lan_readonly: bool = False
    mock: bool = False
    data_dir: Path = Field(default_factory=lambda: Path("data"))
    poll_interval_min_sec: float = Field(default=10.0, ge=5.0, le=120.0, allow_inf_nan=False)
    poll_interval_max_sec: float = Field(default=18.0, ge=5.0, le=300.0, allow_inf_nan=False)
    min_request_gap_sec: float = Field(default=2.0, ge=2.0, allow_inf_nan=False)
    heartbeat_interval_sec: float = Field(default=60.0, gt=0.0, allow_inf_nan=False)
    verify_tls: bool = True

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        parsed = urlparse(cleaned)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "base_url must be a valid http:// or https:// URL with host and no query/fragment"
            )
        return cleaned

    @field_validator("host")
    @classmethod
    def _validate_host(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("host must be non-empty")
        return cleaned

    @model_validator(mode="after")
    def _validate_bounds_and_flags(self) -> AppConfig:
        if self.poll_interval_max_sec < self.poll_interval_min_sec:
            raise ValueError("poll_interval_max_sec must be >= poll_interval_min_sec")
        if self.lan_readonly:
            self.lan = True
        return self

    @property
    def db_path(self) -> Path:
        return self.data_dir / "state.db"

    @property
    def session_path(self) -> Path:
        return self.data_dir / "session.json"
