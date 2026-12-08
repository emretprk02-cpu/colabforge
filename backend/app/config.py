from __future__ import annotations

import secrets
from functools import lru_cache
from typing import Any
from urllib.parse import urlparse

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


_ALLOWED_ORIGIN_SCHEMES = frozenset({"http", "https", "tauri"})
_WEAK_SESSION_SECRET_EXACT = frozenset(
    {
        "changeme",
        "change-me",
        "change-this",
        "secret",
        "password",
        "default",
        "dev-secret",
        "test-secret",
        "placeholder",
        "session-secret",
        "session_secret_key",
    }
)
_WEAK_SESSION_SECRET_PREFIXES = (
    "replace-with-",
    "replace_with_",
    "changeme",
    "change-me",
    "change-this",
    "your-secret",
    "your_secret",
    "secret",
    "password",
)


def _has_forbidden_url_chars(raw_value: str, cleaned: str) -> bool:
    return (
        "?" in cleaned
        or "#" in cleaned
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_value)
        or any(ch.isspace() for ch in cleaned)
    )


def _format_normalized_netloc(hostname: str, port: int | None, field_name: str) -> str:
    if port is not None and not (1 <= port <= 65535):
        raise ValueError(f"Invalid port {port!r} in {field_name}")
    host_part = f"[{hostname}]" if ":" in hostname else hostname
    return f"{host_part}:{port}" if port is not None else host_part


def _validate_origin(raw_origin: str, field_name: str) -> str:
    cleaned = raw_origin.strip().rstrip("/")
    if not cleaned or "*" in cleaned:
        raise ValueError(f"Wildcard '*' is strictly forbidden in {field_name}")
    if _has_forbidden_url_chars(raw_origin, cleaned):
        raise ValueError(
            f"Invalid query, fragment, whitespace, or control characters in {field_name}: {raw_origin!r}"
        )
    if "://" not in cleaned:
        raise ValueError(f"Invalid origin format in {field_name}: {raw_origin!r}")

    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_ORIGIN_SCHEMES:
        raise ValueError(
            f"Unsupported origin scheme {scheme!r} in {field_name}; allowed: http, https, tauri"
        )
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError(f"Userinfo ('@') is strictly forbidden in {field_name}")

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise ValueError(f"Missing valid hostname in {field_name}: {raw_origin!r}")

    if parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment:
        raise ValueError(
            f"Origin in {field_name} must not include path, query, or fragment: {raw_origin!r}"
        )

    netloc = _format_normalized_netloc(hostname, parsed.port, field_name)
    return f"{scheme}://{netloc}"


def _parse_origins(raw: Any) -> list[str]:
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, (list, tuple, set)):
        items = [str(part).strip() for part in raw if str(part).strip()]
    else:
        raise ValueError("ALLOWED_ORIGINS must be a comma-separated string or list of origins")

    if not items:
        raise ValueError("ALLOWED_ORIGINS cannot be empty")

    return [_validate_origin(origin, "ALLOWED_ORIGINS") for origin in items]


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
        default="https://auth-proxy-steel.vercel.app",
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
        if _has_forbidden_url_chars(value, cleaned):
            raise ValueError(
                "AUTH_PROXY_URL must not contain query, fragment, whitespace, or control characters"
            )
        parsed = urlparse(cleaned)
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            raise ValueError("AUTH_PROXY_URL cannot contain userinfo ('@')")
        if parsed.params or parsed.query or parsed.fragment:
            raise ValueError("AUTH_PROXY_URL must not include params, query, or fragment")
        scheme = parsed.scheme.lower()
        hostname = (parsed.hostname or "").lower().rstrip(".")
        if not hostname:
            raise ValueError("AUTH_PROXY_URL must include a valid hostname")
        if scheme == "https" or (scheme == "http" and hostname in ("localhost", "127.0.0.1")):
            netloc = _format_normalized_netloc(hostname, parsed.port, "AUTH_PROXY_URL")
            path = parsed.path.rstrip("/")
            return f"{scheme}://{netloc}{path}"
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
        if _has_forbidden_url_chars(value, cleaned):
            raise ValueError(
                "LOCAL_AUTH_CALLBACK_URL must not contain query, fragment, whitespace, or control characters"
            )
        parsed = urlparse(cleaned)
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            raise ValueError("LOCAL_AUTH_CALLBACK_URL cannot contain userinfo ('@')")
        if parsed.params or parsed.query or parsed.fragment:
            raise ValueError(
                "LOCAL_AUTH_CALLBACK_URL must not include params, query, or fragment"
            )
        scheme = parsed.scheme.lower()
        hostname = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
        if scheme == "colabagent" and hostname == "auth" and parsed.path == "/callback":
            if port is not None:
                raise ValueError("LOCAL_AUTH_CALLBACK_URL colabagent:// must not include a port")
            return "colabagent://auth/callback"
        if (
            scheme in ("http", "https")
            and hostname in ("localhost", "127.0.0.1")
            and parsed.path == "/auth/callback"
        ):
            netloc = _format_normalized_netloc(hostname, port, "LOCAL_AUTH_CALLBACK_URL")
            return f"{scheme}://{netloc}/auth/callback"
        raise ValueError(
            "LOCAL_AUTH_CALLBACK_URL must be a local /auth/callback URL "
            "(localhost/127.0.0.1) or Tauri deep-link colabagent://auth/callback"
        )

    @field_validator("session_secret_key")
    @classmethod
    def validate_session_secret_key(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 16:
            raise ValueError("SESSION_SECRET_KEY must be at least 16 non-whitespace characters")
        lowered = cleaned.lower()
        if (
            len(set(cleaned)) <= 1
            or lowered in _WEAK_SESSION_SECRET_EXACT
            or lowered.startswith(_WEAK_SESSION_SECRET_PREFIXES)
            or "replace-with-" in lowered
            or "changeme" in lowered
        ):
            raise ValueError(
                "SESSION_SECRET_KEY must not be a weak placeholder or repeated character"
            )
        return cleaned

    @field_validator("cookie_domain")
    @classmethod
    def validate_cookie_domain(cls, value: str) -> str:
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError("COOKIE_DOMAIN must not contain control characters")
        cleaned = value.strip().lower()
        if not cleaned:
            return ""
        if (
            "://" in cleaned
            or "/" in cleaned
            or "?" in cleaned
            or "#" in cleaned
            or ":" in cleaned
            or ";" in cleaned
            or "," in cleaned
            or any(ch.isspace() for ch in cleaned)
        ):
            raise ValueError(
                "COOKIE_DOMAIN must be a bare hostname without scheme, port, path, delimiter, or control characters"
            )
        return cleaned

    @field_validator("frontend_origin")
    @classmethod
    def validate_frontend_origin(cls, value: str) -> str:
        return _validate_origin(value, "FRONTEND_ORIGIN")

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
