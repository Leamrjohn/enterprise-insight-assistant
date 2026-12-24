"""Platform database, business database, Redis and local storage."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from pydantic import SecretStr, field_validator

from app.core.config.app import resolve_backend_path
from app.core.config.base import (
    BACKEND_DIR,
    ConfigDomain,
    require_non_negative,
    require_positive,
)


class InfraConfig(ConfigDomain):
    storage_dir: Path = BACKEND_DIR / "storage"
    redis_url: str = "redis://127.0.0.1:6379/0"
    database_host: str = "127.0.0.1"
    database_port: int = 5432
    database_name: str = "agent_platform"
    database_user: str = "agent_app"
    database_password: SecretStr = SecretStr("")
    database_echo: bool = False
    database_pool_size: int = 5
    database_max_overflow: int = 10
    database_pool_timeout_seconds: int = 5
    business_database_host: str = "business_db"
    business_database_port: int = 5432
    business_database_name: str = "business_data"
    business_database_user: str = "business_readonly"
    business_database_password: SecretStr = SecretStr("")
    # M1: the agent-tools service; 5 s so an outage fails clearly (R3 T6 target).
    tool_server_url: str = "http://tools:8090/mcp"
    tool_server_timeout_seconds: float = 5.0
    # Optional Langfuse backend proxy settings (never exposed to browser clients).
    langfuse_host: str = ""
    langfuse_public_url: str = ""
    langfuse_public_key: str = ""
    langfuse_secret_key: SecretStr = SecretStr("")
    langfuse_project_id: str = ""

    @field_validator("tool_server_timeout_seconds")
    @classmethod
    def infra_validate_tool_server_timeout(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("tool_server_timeout_seconds must be positive")
        return value

    @field_validator("redis_url")
    @classmethod
    def infra_validate_redis_url(cls, value: str) -> str:
        # An unescaped / # or ? in the password moves part of it into the port, the
        # database number or an option name, which redis-py and Celery then quote.
        try:
            parts = urlsplit(value)
            _ = parts.port
            if parts.scheme in ("redis", "rediss"):
                int(parts.path.strip("/") or 0)
            options_ok = all(
                re.fullmatch("[a-z_]+", name) for name, _ in parse_qsl(parts.query)
            )
        except ValueError:
            options_ok = False
        if not options_ok:
            raise ValueError(
                "REDIS_URL is not a valid URL; "
                "percent-encode special characters in its password"
            )
        return value

    @field_validator("storage_dir", mode="before")
    @classmethod
    def infra_resolve_storage_dir(cls, value: str | Path) -> Path:
        return resolve_backend_path(value)

    @field_validator("database_pool_size", "database_pool_timeout_seconds")
    @classmethod
    def infra_validate_positive_int(cls, value: int) -> int:
        return require_positive(value)

    @field_validator("database_max_overflow")
    @classmethod
    def infra_validate_non_negative_int(cls, value: int) -> int:
        return require_non_negative(value)

    @property
    def upload_dir(self) -> Path:
        return self.storage_dir / "uploads"

    @property
    def input_artifact_quarantine_dir(self) -> Path:
        return self.storage_dir / "input-artifacts" / "quarantine"

    @property
    def knowledge_dir(self) -> Path:
        return self.storage_dir / "knowledge"

    @property
    def faiss_dir(self) -> Path:
        return self.storage_dir / "faiss"
