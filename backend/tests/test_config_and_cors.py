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


def test_session_secret_key_rejects_weak_and_whitespace() -> None:
    for weak_key in (
        "                ",
        "replace-with-session-secret-key",
        "changeme-1234567890",
        "secret-1234567890",
        "password-1234567890",
        "aaaaaaaaaaaaaaaa",
    ):
        with pytest.raises(ValidationError):
            Settings(session_secret_key=weak_key)

    valid = Settings(session_secret_key="v9K!mP2xQ8zL4nR7wT1yB6cF3hJ5dN0s")
    assert len(valid.session_secret_key) == 32


def test_origins_and_cookie_domain_strict_validation() -> None:
    valid = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000,http://127.0.0.1:3000,tauri://localhost,http://tauri.localhost",
        cookie_domain="  example.com  ",
    )
    assert valid.allowed_origins == [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "tauri://localhost",
        "http://tauri.localhost",
    ]
    assert valid.cookie_domain == "example.com"

    for bad_origin in (
        "http://user@localhost:3000",
        "http://localhost:3000/path",
        "http://localhost:3000?a=1",
        "http://localhost:3000#frag",
        "ftp://localhost:3000",
        "http://",
    ):
        with pytest.raises(ValidationError):
            Settings(allowed_origins=bad_origin)
        with pytest.raises(ValidationError):
            Settings(frontend_origin=bad_origin)

    for bad_domain in (
        "http://localhost",
        "localhost/path",
        "localhost:8000",
        "bad\ndomain",
        "bad domain",
        "example.com; Path=/",
        "example.com,evil.com",
    ):
        with pytest.raises(ValidationError):
            Settings(cookie_domain=bad_domain)

    # Normalized lowercase hostname[:port] and query/fragment/whitespace/control char rejection
    normalized = Settings(
        auth_proxy_url="HTTPS://AUTH.COLAB-AGENT.WORKERS.DEV:8443/",
        local_auth_callback_url="HTTP://LOCALHOST:8000/auth/callback",
        frontend_origin="HTTP://LOCALHOST:3000/",
        allowed_origins="HTTP://127.0.0.1:3000,TAURI://LOCALHOST",
        cookie_domain="  EXAMPLE.COM  ",
    )
    assert normalized.auth_proxy_url == "https://auth.colab-agent.workers.dev:8443"
    assert normalized.local_auth_callback_url == "http://localhost:8000/auth/callback"
    assert normalized.frontend_origin == "http://localhost:3000"
    assert normalized.allowed_origins == ["http://127.0.0.1:3000", "tauri://localhost"]
    assert normalized.cookie_domain == "example.com"

    for bad_proxy_url in (
        "https://auth.example.com?foo=bar",
        "https://auth.example.com#frag",
        "https://auth.example.com?",
        "https://auth.example.com#",
        "https://auth.example.com/bad path",
        "https://auth.example.com\n",
    ):
        with pytest.raises(ValidationError):
            Settings(auth_proxy_url=bad_proxy_url)

    for bad_cb_url in (
        "http://localhost:8000/auth/callback?x=1",
        "http://localhost:8000/auth/callback#frag",
        "http://localhost:8000/auth/callback?",
        "http://localhost:8000/auth/callback\t",
    ):
        with pytest.raises(ValidationError):
            Settings(local_auth_callback_url=bad_cb_url)
