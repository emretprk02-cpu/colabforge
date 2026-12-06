from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import Settings
from app.main import create_app
from app.services.http_client import get_shared_http_client


def test_allowed_origins_rejects_wildcard() -> None:
    with pytest.raises(ValidationError, match="Wildcard"):
        Settings(allowed_origins="*")

    with pytest.raises(ValidationError, match="Wildcard"):
        Settings(allowed_origins="http://localhost:3000, *")

    with pytest.raises(ValidationError, match="Wildcard"):
        Settings(allowed_origins="https://*.example.com")


def test_frontend_origin_rejects_wildcard() -> None:
    with pytest.raises(ValidationError):
        Settings(frontend_origin="*")


def test_auth_proxy_and_callback_validation_and_zero_client_secret() -> None:
    # Zero client secret: Settings must NEVER define Google OAuth client secret/id fields
    assert "google_client_secret" not in Settings.model_fields
    assert "google_client_id" not in Settings.model_fields
    assert "google_redirect_uri" not in Settings.model_fields

    # Valid production HTTPS and local dev HTTP proxy URLs
    prod = Settings(auth_proxy_url="https://auth.colab-agent.workers.dev/")
    assert prod.auth_proxy_url == "https://auth.colab-agent.workers.dev"

    local_dev = Settings(auth_proxy_url="http://localhost:8787")
    assert local_dev.auth_proxy_url == "http://localhost:8787"

    local_ip = Settings(auth_proxy_url="http://127.0.0.1:8787")
    assert local_ip.auth_proxy_url == "http://127.0.0.1:8787"

    # Invalid proxy URLs rejected
    for bad_proxy in (
        "http://auth.colab-agent.workers.dev",
        "https://*.workers.dev",
        "https://user:pass@auth.colab-agent.workers.dev",
        "ftp://auth.colab-agent.workers.dev",
    ):
        with pytest.raises(ValidationError):
            Settings(auth_proxy_url=bad_proxy)

    # Valid local & Tauri deep-link callback URLs
    assert (
        Settings(local_auth_callback_url="http://localhost:8000/auth/callback").local_auth_callback_url
        == "http://localhost:8000/auth/callback"
    )
    assert (
        Settings(local_auth_callback_url="http://127.0.0.1:8000/auth/callback").local_auth_callback_url
        == "http://127.0.0.1:8000/auth/callback"
    )
    assert (
        Settings(local_auth_callback_url="colabagent://auth/callback").local_auth_callback_url
        == "colabagent://auth/callback"
    )

    # Untrusted callback URLs rejected
    for bad_cb in (
        "https://evil.example.com/auth/callback",
        "http://localhost:8000/wrong/path",
        "http://user@localhost:8000/auth/callback",
    ):
        with pytest.raises(ValidationError):
            Settings(local_auth_callback_url=bad_cb)


def test_cors_allows_configured_origins_and_blocks_unknown() -> None:
    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000,tauri://localhost",
    )
    app = create_app(settings=settings)
    client = TestClient(app)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    allowed = client.options(
        "/health",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert allowed.status_code == 200
    assert allowed.headers.get("access-control-allow-origin") == "http://localhost:3000"
    assert allowed.headers.get("access-control-allow-credentials") == "true"

    blocked = client.options(
        "/health",
        headers={
            "Origin": "https://evil.example.net",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert blocked.headers.get("access-control-allow-origin") is None


def test_fastapi_lifespan_initializes_and_closes_shared_http_client() -> None:
    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
    )
    app = create_app(settings=settings)
    assert "Central Auth Proxy" in (app.description or "")

    with TestClient(app) as client:
        active_http = get_shared_http_client()
        assert active_http is not None
        assert active_http.is_closed is False
        resp = client.get("/health")
        assert resp.status_code == 200

    assert get_shared_http_client() is None
    assert active_http.is_closed is True
