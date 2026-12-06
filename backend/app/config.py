from __future__ import annotations

import secrets
from functools import lru_cache
from typing import Any
from urllib.parse import urlparse

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _parse_origins(raw: Any) -> list[str]:
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, (list, tuple, set)):
        items = [str(part).strip() for part in raw if str(part).strip()]
    else:
        raise ValueError("ALLOWED_ORIGINS must be a comma-separated string or list of origins")

    if not items:
        raise ValueError("ALLOWED_ORIGINS cannot be empty")

    for origin in items:
        if origin == "*" or "*" in origin:
            raise ValueError("Wildcard '*' is strictly forbidden in ALLOWED_ORIGINS")
        if "://" not in origin:
            raise ValueError(f"Invalid origin format in ALLOWED_ORIGINS: {origin!r}")

    return items


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        populate_by_name=True,
        extra="ignore",
    )

    # Central Auth Proxy (Zero Client Secret — PKCE flow)
    auth_proxy_url: str = Field(
        default="https://auth.colab-agent.workers.dev",
        validation_alias="AUTH_PROXY_URL",
    )
    local_auth_callback_url: str = Field(
        default="http://localhost:8000/auth/callback",
        validation_alias="LOCAL_AUTH_CALLBACK_URL",
    )

    # Local Encrypted Session & Cookie Security
    session_secret_key: str = Field(
        default_factory=lambda: secrets.token_urlsafe(32),
        min_length=16,
    )
    session_cookie_name: str = Field(default="colab_agent_sid")
    cookie_secure: bool = Field(default=False)
    cookie_domain: str = Field(default="")
    session_ttl_seconds: int = Field(default=86400, ge=300)

    # Frontend & Strict CORS (NEVER '*')
    frontend_origin: str = Field(default="http://localhost:3000")
    allowed_origins: str | list[str] = Field(
        default="http://localhost:3000,http://127.0.0.1:3000,tauri://localhost,http://tauri.localhost"
    )

    # Colab Execution Bridge (Official Colab API / MCP or local colab CLI)
    colab_mcp_url: str = Field(default="https://colaboratory.googleapis.com/mcp")
    colab_cli_bin: str = Field(default="colab")
    colab_auth_token: str = Field(default="")

    # Isolated llama-server Endpoint
    llama_server_base_url: str = Field(default="http://127.0.0.1:8080")
    llama_server_timeout_seconds: int = Field(default=120, ge=5)

    # Watchdog Webhook Shared Secret (fail-closed when empty or placeholder)
    watchdog_shared_secret: str = Field(default="")

    # Optional Hugging Face Token
    hf_token: str = Field(default="")

    # Agent Safety Limits
    max_autonomous_turns: int = Field(default=10, ge=1, le=10)
    cell_execution_timeout_seconds: int = Field(default=300, ge=1, le=300)
    watchdog_warning_seconds: int = Field(default=1500, ge=60)
    watchdog_shutdown_seconds: int = Field(default=1800, ge=120)

    @field_validator("auth_proxy_url")
    @classmethod
    def validate_auth_proxy_url(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        if not cleaned or "*" in cleaned:
            raise ValueError("AUTH_PROXY_URL must be an explicit URL and cannot contain '*'")
        parsed = urlparse(cleaned)
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            raise ValueError("AUTH_PROXY_URL cannot contain userinfo ('@')")
        scheme = parsed.scheme.lower()
        hostname = (parsed.hostname or "").lower().rstrip(".")
        if not hostname:
            raise ValueError("AUTH_PROXY_URL must include a valid hostname")
        if scheme == "https":
            return cleaned
        if scheme == "http" and hostname in ("localhost", "127.0.0.1"):
            return cleaned
        raise ValueError(
            "AUTH_PROXY_URL must use https:// (or http://localhost / http://127.0.0.1 for local dev)"
        )

    @field_validator("local_auth_callback_url")
    @classmethod
    def validate_local_auth_callback_url(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or "*" in cleaned:
            raise ValueError(
                "LOCAL_AUTH_CALLBACK_URL must be an explicit callback URL and cannot contain '*'"
            )
        parsed = urlparse(cleaned)
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            raise ValueError("LOCAL_AUTH_CALLBACK_URL cannot contain userinfo ('@')")
        scheme = parsed.scheme.lower()
        hostname = (parsed.hostname or "").lower().rstrip(".")
        if scheme == "colabagent" and hostname == "auth" and parsed.path == "/callback":
            return cleaned
        if (
            scheme in ("http", "https")
            and hostname in ("localhost", "127.0.0.1")
            and parsed.path == "/auth/callback"
        ):
            return cleaned
        raise ValueError(
            "LOCAL_AUTH_CALLBACK_URL must be a local /auth/callback URL "
            "(localhost/127.0.0.1) or Tauri deep-link colabagent://auth/callback"
        )

    @field_validator("frontend_origin")
    @classmethod
    def validate_frontend_origin(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        if not cleaned or "*" in cleaned:
            raise ValueError("FRONTEND_ORIGIN must be an explicit origin and cannot contain '*'")
        if "://" not in cleaned:
            raise ValueError("FRONTEND_ORIGIN must include a scheme (e.g. http://localhost:3000)")
        return cleaned

    @field_validator("allowed_origins")
    @classmethod
    def validate_allowed_origins(cls, value: Any) -> list[str]:
        return _parse_origins(value)

    @property
    def cors_origins(self) -> list[str]:
        origins = list(self.allowed_origins)
        if self.frontend_origin not in origins:
            origins.append(self.frontend_origin)
        return origins


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
