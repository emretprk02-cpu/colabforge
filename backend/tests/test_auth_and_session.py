from __future__ import annotations

import base64
import hashlib
import json
from urllib.parse import parse_qs, urlparse

import httpx
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.main import create_app
from app.routers.auth import OAUTH_STATE_COOKIE_NAME, get_oauth_http_client
from app.services.session_store import SessionStore, get_session_store


def _build_test_settings() -> Settings:
    return Settings(
        auth_proxy_url="https://auth.colab-agent.workers.dev",
        local_auth_callback_url="http://localhost:8000/auth/callback",
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000,tauri://localhost",
        cookie_secure=False,
        watchdog_shared_secret="super-secret-watchdog-token",
    )


def _s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(
        b"="
    ).decode("ascii")


def test_auth_login_redirects_to_central_proxy_with_pkce() -> None:
    settings = _build_test_settings()
    store = SessionStore(secret_key=settings.session_secret_key)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store

    client = TestClient(app)
    resp = client.get("/auth/login?mode=json")
    assert resp.status_code == 200
    data = resp.json()
    assert data["state"]
    assert OAUTH_STATE_COOKIE_NAME in resp.headers.get("set-cookie", "")

    parsed = urlparse(data["authorization_url"])
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == (
        "https://auth.colab-agent.workers.dev/auth/login"
    )
    query = parse_qs(parsed.query)
    assert query["redirect_uri"] == ["http://localhost:8000/auth/callback"]
    assert query["code_challenge_method"] == ["S256"]
    assert len(query["code_challenge"][0]) >= 40
    assert query["state"] == [data["state"]]

    redirect_resp = client.get("/auth/login", follow_redirects=False)
    assert redirect_resp.status_code == 302
    assert redirect_resp.headers["location"].startswith(
        "https://auth.colab-agent.workers.dev/auth/login?"
    )


def test_auth_callback_pkce_exchange_encrypted_session_refresh_and_logout() -> None:
    settings = _build_test_settings()
    store = SessionStore(secret_key=settings.session_secret_key)
    captured_requests: list[tuple[str, str]] = []
    recorded_challenge: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append((request.method, str(request.url)))
        if str(request.url) == "https://auth.colab-agent.workers.dev/auth/exchange":
            body = json.loads(request.content.decode("utf-8"))
            assert body["exchange_code"] == "one-time-exchange-code-999"
            assert body["redirect_uri"] == "http://localhost:8000/auth/callback"
            assert _s256(body["code_verifier"]) == recorded_challenge["challenge"]
            return httpx.Response(
                200,
                json={
                    "access_token": "ya29.real-access-token",
                    "refresh_token": "1//real-refresh-token",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                },
            )
        if str(request.url) == "https://www.googleapis.com/oauth2/v2/userinfo":
            assert request.headers.get("Authorization") == "Bearer ya29.real-access-token"
            return httpx.Response(
                200,
                json={
                    "id": "google-sub-12345",
                    "email": "developer@example.com",
                    "name": "Ada Lovelace",
                    "picture": "https://lh3.googleusercontent.com/avatar.png",
                    "verified_email": True,
                },
            )
        if str(request.url) == "https://auth.colab-agent.workers.dev/auth/refresh":
            body = json.loads(request.content.decode("utf-8"))
            assert body == {"refresh_token": "1//real-refresh-token"}
            return httpx.Response(
                200,
                json={
                    "access_token": "ya29.refreshed-access-token",
                    "expires_in": 3599,
                },
            )
        return httpx.Response(404)

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_oauth_http_client] = lambda: async_client

    client = TestClient(app)

    # Start PKCE login flow
    login_data = client.get("/auth/login?mode=json").json()
    state = login_data["state"]
    recorded_challenge["challenge"] = parse_qs(urlparse(login_data["authorization_url"]).query)[
        "code_challenge"
    ][0]

    # Raw tokens in callback URL query string MUST be strictly rejected with 400
    for bad_query in (
        f"/auth/callback?access_token=ya29.leak&state={state}",
        f"/auth/callback?refresh_token=1//leak&state={state}",
        f"/auth/callback?exchange_code=abc&state={state}&sid=leak",
    ):
        assert client.get(bad_query).status_code == 400

    # Invalid CSRF state must fail
    bad_state = client.get("/auth/callback?exchange_code=abc&state=wrong-state")
    assert bad_state.status_code == 400

    # Valid callback exchanges one-time exchange_code via Central Auth Proxy
    cb_resp = client.get(
        f"/auth/callback?exchange_code=one-time-exchange-code-999&state={state}",
        follow_redirects=False,
    )
    assert cb_resp.status_code == 302
    location = cb_resp.headers["location"]
    assert location == "http://localhost:3000/"
    assert "sid=" not in location
    assert "token" not in location

    set_cookie = cb_resp.headers.get("set-cookie", "")
    assert "colab_agent_sid=" in set_cookie
    assert "httponly" in set_cookie.lower()
    assert "samesite=lax" in set_cookie.lower()

    assert ("POST", "https://auth.colab-agent.workers.dev/auth/exchange") in captured_requests
    assert ("GET", "https://www.googleapis.com/oauth2/v2/userinfo") in captured_requests

    # Verify tokens are encrypted at rest with Fernet in SessionStore (never raw plaintext)
    sid_cookie = client.cookies.get("colab_agent_sid")
    assert sid_cookie
    stored = store.get_session(sid_cookie)
    assert stored is not None
    assert isinstance(stored._encrypted_access_token, bytes)
    assert isinstance(stored._encrypted_refresh_token, bytes)
    assert b"ya29.real-access-token" not in stored._encrypted_access_token
    assert b"1//real-refresh-token" not in stored._encrypted_refresh_token
    assert "access_token" not in stored.__dict__
    assert "refresh_token" not in stored.__dict__
    assert stored.get_access_token() == "ya29.real-access-token"
    assert stored.get_refresh_token() == "1//real-refresh-token"

    # Authenticated /auth/me via HttpOnly cookie succeeds
    me_resp = client.get("/auth/me")
    assert me_resp.status_code == 200
    assert me_resp.json()["email"] == "developer@example.com"
    assert me_resp.json()["name"] == "Ada Lovelace"

    # Passing ?sid= in URL query string MUST be strictly rejected
    sid_query_resp = client.get(f"/auth/me?sid={sid_cookie}")
    assert sid_query_resp.status_code == 400

    # POST /auth/refresh uses Central Auth Proxy and updates encrypted token
    refresh_resp = client.post("/auth/refresh")
    assert refresh_resp.status_code == 200
    refresh_body = refresh_resp.json()
    assert refresh_body["ok"] is True
    assert refresh_body["expires_in"] == 3599
    assert stored.get_access_token() == "ya29.refreshed-access-token"
    assert b"ya29.refreshed-access-token" not in stored._encrypted_access_token

    # Logout clears server session and cookie
    logout_resp = client.post("/auth/logout")
    assert logout_resp.status_code == 200
    assert logout_resp.json()["ok"] is True

    after_logout = client.get("/auth/me")
    assert after_logout.status_code == 401


def test_auth_loopback_host_and_origin_parity_with_strict_cors_guard() -> None:
    settings = Settings(
        auth_proxy_url="https://auth.colab-agent.workers.dev",
        local_auth_callback_url="http://localhost:8000/auth/callback",
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000,http://127.0.0.1:3000,tauri://localhost",
        cookie_secure=False,
        watchdog_shared_secret="super-secret-watchdog-token",
    )
    store = SessionStore(secret_key=settings.session_secret_key)
    exchange_redirect_uris: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://auth.colab-agent.workers.dev/auth/exchange":
            body = json.loads(request.content.decode("utf-8"))
            exchange_redirect_uris.append(body["redirect_uri"])
            return httpx.Response(
                200,
                json={
                    "access_token": "ya29.loopback-token",
                    "refresh_token": "1//loopback-refresh",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                },
            )
        if str(request.url) == "https://www.googleapis.com/oauth2/v2/userinfo":
            return httpx.Response(
                200,
                json={
                    "id": "google-sub-loopback",
                    "email": "loopback@example.com",
                    "name": "Loopback User",
                    "verified_email": True,
                },
            )
        return httpx.Response(404)

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_oauth_http_client] = lambda: async_client

    # 1) 127.0.0.1 host + allowlisted 127.0.0.1 origin preserves exact loopback parity
    client_127 = TestClient(app)
    login_resp = client_127.get(
        "/auth/login?mode=json",
        headers={
            "Host": "127.0.0.1:8000",
            "Origin": "http://127.0.0.1:3000",
        },
    )
    assert login_resp.status_code == 200
    login_data = login_resp.json()
    query = parse_qs(urlparse(login_data["authorization_url"]).query)
    assert query["redirect_uri"] == ["http://127.0.0.1:8000/auth/callback"]

    cb_resp = client_127.get(
        f"/auth/callback?exchange_code=loopback-code-1&state={login_data['state']}",
        headers={"Host": "127.0.0.1:8000"},
        follow_redirects=False,
    )
    assert cb_resp.status_code == 302
    assert cb_resp.headers["location"] == "http://127.0.0.1:3000/"
    assert exchange_redirect_uris == ["http://127.0.0.1:8000/auth/callback"]

    # 2) Non-CORS Origin (https://evil.example) is NEVER honored
    client_evil = TestClient(app)
    evil_login = client_evil.get(
        "/auth/login?mode=json",
        headers={
            "Host": "localhost:8000",
            "Origin": "https://evil.example",
        },
    )
    assert evil_login.status_code == 200
    evil_data = evil_login.json()
    evil_query = parse_qs(urlparse(evil_data["authorization_url"]).query)
    assert evil_query["redirect_uri"] == ["http://localhost:8000/auth/callback"]

    evil_cb = client_evil.get(
        f"/auth/callback?exchange_code=loopback-code-2&state={evil_data['state']}",
        headers={"Host": "localhost:8000"},
        follow_redirects=False,
    )
    assert evil_cb.status_code == 302
    assert evil_cb.headers["location"] == "http://localhost:3000/"
    assert "evil.example" not in evil_cb.headers["location"]
    assert exchange_redirect_uris == [
        "http://127.0.0.1:8000/auth/callback",
        "http://localhost:8000/auth/callback",
    ]
