from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.main import create_app
from app.routers.auth import (
    OAUTH_STATE_COOKIE_NAME,
    _extract_origin_from_header,
    _extract_request_hostname,
    _parse_expires_in,
    get_oauth_http_client,
)
from app.schemas.auth import UserProfile
from app.services.session_store import (
    ABSOLUTE_SESSION_TTL_SECONDS,
    MAX_OAUTH_STATES,
    MAX_SESSIONS,
    SessionStore,
    get_session_store,
)
from app.services.ws_manager import WebSocketManager, get_ws_manager


class RecordingWebSocketManager(WebSocketManager):
    def __init__(self) -> None:
        super().__init__()
        self.closed_sessions: list[str] = []

    async def close_session_connections(
        self,
        session_id: str,
        *,
        code: int = 4401,
        reason: str = "Session ended",
    ) -> int:
        self.closed_sessions.append(session_id)
        return await super().close_session_connections(session_id, code=code, reason=reason)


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


def test_extract_hostname_ipv6_and_referer_loopback_parity() -> None:
    fake_req = SimpleNamespace(
        url=SimpleNamespace(hostname=None),
        headers={"host": "[::1]:8000"},
    )
    assert _extract_request_hostname(fake_req) == "::1"  # type: ignore[arg-type]

    settings = Settings(
        auth_proxy_url="https://auth.colab-agent.workers.dev",
        local_auth_callback_url="http://localhost:8000/auth/callback",
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000,http://127.0.0.1:3000,tauri://localhost",
        cookie_secure=False,
    )
    store = SessionStore(secret_key=settings.session_secret_key)
    captured_fe: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://auth.colab-agent.workers.dev/auth/exchange":
            return httpx.Response(
                200,
                json={"access_token": "ya29.ref", "refresh_token": "1//ref", "expires_in": 3600},
            )
        if str(request.url) == "https://www.googleapis.com/oauth2/v2/userinfo":
            return httpx.Response(
                200,
                json={"id": "u-ref", "email": "ref@example.com", "name": "Ref", "verified_email": True},
            )
        return httpx.Response(404)

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_oauth_http_client] = lambda: async_client

    # 1) Redirect mode with Referer fallback (no Origin header)
    client = TestClient(app)
    login_resp = client.get(
        "/auth/login",
        headers={"Host": "127.0.0.1:8000", "Referer": "http://127.0.0.1:3000/login"},
        follow_redirects=False,
    )
    assert login_resp.status_code == 302
    proxy_query = parse_qs(urlparse(login_resp.headers["location"]).query)
    assert proxy_query["redirect_uri"] == ["http://127.0.0.1:8000/auth/callback"]
    cb_resp = client.get(
        f"/auth/callback?exchange_code=ref-code&state={proxy_query['state'][0]}",
        headers={"Host": "127.0.0.1:8000"},
        follow_redirects=False,
    )
    assert cb_resp.status_code == 302
    assert cb_resp.headers["location"] == "http://127.0.0.1:3000/"

    # 2) Mismatched Host (localhost) vs Origin (127.0.0.1) enforces parity onto cookie host (localhost)
    client_mismatch = TestClient(app)
    mismatch_login = client_mismatch.get(
        "/auth/login?mode=json",
        headers={"Host": "localhost:8000", "Origin": "http://127.0.0.1:3000"},
    )
    m_data = mismatch_login.json()
    m_cb = client_mismatch.get(
        f"/auth/callback?exchange_code=m-code&state={m_data['state']}",
        headers={"Host": "localhost:8000"},
        follow_redirects=False,
    )
    assert m_cb.status_code == 302
    captured_fe.append(m_cb.headers["location"])
    assert captured_fe == ["http://localhost:3000/"]


def test_auth_callback_hardening_old_session_cleanup_502_403_and_logout_ws_close() -> None:
    settings = _build_test_settings()
    store = SessionStore(secret_key=settings.session_secret_key)
    mode = {"behavior": "ok"}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://auth.colab-agent.workers.dev/auth/exchange":
            if mode["behavior"] == "network_err":
                raise httpx.ConnectError("upstream unreachable", request=request)
            if mode["behavior"] == "bad_json":
                return httpx.Response(200, content=b"{not-json")
            return httpx.Response(
                200,
                json={"access_token": "ya29.tok", "refresh_token": "1//ref", "expires_in": 3600},
            )
        if str(request.url) == "https://www.googleapis.com/oauth2/v2/userinfo":
            if mode["behavior"] == "unverified":
                return httpx.Response(
                    200,
                    json={"id": "u-1", "email": "unverified@example.com", "name": "NoVerify"},
                )
            return httpx.Response(
                200,
                json={"id": "u-1", "email": "ok@example.com", "name": "OK", "verified_email": True},
            )
        return httpx.Response(404)

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    ws_mgr = RecordingWebSocketManager()
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_oauth_http_client] = lambda: async_client
    app.dependency_overrides[get_ws_manager] = lambda: ws_mgr

    client = TestClient(app)

    # 1) Callback error with mismatched/missing state MUST NOT clear OAuth state cookie
    state1 = client.get("/auth/login?mode=json").json()["state"]
    mismatch_err_cb = client.get("/auth/callback?error=access_denied&state=wrong-state")
    assert mismatch_err_cb.status_code == 400
    assert f'{OAUTH_STATE_COOKIE_NAME}=""' not in mismatch_err_cb.headers.get("set-cookie", "")

    no_state_err_cb = client.get("/auth/callback?error=access_denied")
    assert no_state_err_cb.status_code == 400
    assert f'{OAUTH_STATE_COOKIE_NAME}=""' not in no_state_err_cb.headers.get("set-cookie", "")

    # Matching state clears OAuth state cookie
    err_cb = client.get(f"/auth/callback?error=access_denied&state={state1}")
    assert err_cb.status_code == 400
    assert f'{OAUTH_STATE_COOKIE_NAME}=""' in err_cb.headers.get("set-cookie", "")

    # 2) Network error -> 502 and clears OAuth state cookie
    mode["behavior"] = "network_err"
    state2 = client.get("/auth/login?mode=json").json()["state"]
    net_cb = client.get(f"/auth/callback?exchange_code=c&state={state2}")
    assert net_cb.status_code == 502
    assert f'{OAUTH_STATE_COOKIE_NAME}=""' in net_cb.headers.get("set-cookie", "")

    # 3) Malformed JSON -> 502
    mode["behavior"] = "bad_json"
    state3 = client.get("/auth/login?mode=json").json()["state"]
    json_cb = client.get(f"/auth/callback?exchange_code=c&state={state3}")
    assert json_cb.status_code == 502

    # 4) Missing/false verified_email -> 403
    mode["behavior"] = "unverified"
    state4 = client.get("/auth/login?mode=json").json()["state"]
    unverified_cb = client.get(f"/auth/callback?exchange_code=c&state={state4}")
    assert unverified_cb.status_code == 403

    # 5) Re-login deletes pre-existing session and closes its WS connections
    mode["behavior"] = "ok"
    old_session = store.create_session(
        user=UserProfile(id="old-u", email="old@example.com", name="Old", verified_email=True),
        access_token="old-tok",
    )
    client.cookies.set(
        settings.session_cookie_name,
        old_session.session_id,
        domain="testserver.local",
    )
    state5 = client.get("/auth/login?mode=json").json()["state"]
    ok_cb = client.get(f"/auth/callback?exchange_code=c&state={state5}", follow_redirects=False)
    assert ok_cb.status_code == 302
    assert store.get_session(old_session.session_id) is None
    assert old_session.session_id in ws_mgr.closed_sessions
    new_sid = ok_cb.cookies.get(settings.session_cookie_name)
    assert new_sid and new_sid != old_session.session_id

    # 6) Logout invokes ws_manager.close_session_connections(session_id)
    logout_resp = client.post("/auth/logout")
    assert logout_resp.status_code == 200
    assert ws_mgr.closed_sessions == [old_session.session_id, new_sid]


@pytest.mark.asyncio
async def test_auth_refresh_singleflight_lock_and_upstream_failure_handling() -> None:
    settings = _build_test_settings()
    store = SessionStore(secret_key=settings.session_secret_key)
    session = store.create_session(
        user=UserProfile(id="r-u", email="r@example.com", name="Refresh"),
        access_token="initial-access",
        refresh_token="1//refresh",
        expires_in=60,
    )

    upstream_calls = 0
    refresh_mode = {"kind": "ok"}

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal upstream_calls
        if str(request.url) == "https://auth.colab-agent.workers.dev/auth/refresh":
            upstream_calls += 1
            await asyncio.sleep(0.05)
            if refresh_mode["kind"] == "net_err":
                raise httpx.ConnectError("network down", request=request)
            if refresh_mode["kind"] == "delete_mid_flight":
                store.delete_session(session.session_id)
            return httpx.Response(
                200,
                json={"access_token": "fresh-access-1", "expires_in": 3600},
            )
        return httpx.Response(404)

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_oauth_http_client] = lambda: async_client

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        cookies={settings.session_cookie_name: session.session_id},
    ) as client:
        r1, r2 = await asyncio.gather(
            client.post("/auth/refresh"),
            client.post("/auth/refresh"),
        )
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert upstream_calls == 1
        assert store.get_session(session.session_id).get_access_token() == "fresh-access-1"  # type: ignore[union-attr]

        refresh_mode["kind"] = "net_err"
        err_resp = await client.post("/auth/refresh")
        assert err_resp.status_code == 502

        refresh_mode["kind"] = "delete_mid_flight"
        deleted_resp = await client.post("/auth/refresh")
        assert deleted_resp.status_code == 401


def test_session_store_limits_absolute_ttl_and_refresh_lock_cleanup() -> None:
    assert MAX_OAUTH_STATES == 5000
    assert MAX_SESSIONS == 1000
    assert ABSOLUTE_SESSION_TTL_SECONDS == 7 * 86400

    store = SessionStore(
        ttl_seconds=600,
        secret_key="x" * 15 + "y",
        max_sessions=2,
        max_oauth_states=2,
        absolute_ttl_seconds=5,
    )

    s1 = store.create_oauth_state()
    s2 = store.create_oauth_state()
    s3 = store.create_oauth_state()
    assert store.consume_oauth_state(s1.state) is None
    assert store.consume_oauth_state(s2.state) is not None
    assert store.consume_oauth_state(s3.state) is not None

    u = UserProfile(id="u1", email="u1@example.com", name="U1")
    sess1 = store.create_session(user=u, access_token="t1")
    sess2 = store.create_session(user=u, access_token="t2")
    sess3 = store.create_session(user=u, access_token="t3")
    assert store.get_session(sess1.session_id) is None
    assert store.get_session(sess2.session_id) is not None
    assert store.get_session(sess3.session_id) is not None

    lock = store.get_refresh_lock(sess2.session_id)
    assert isinstance(lock, asyncio.Lock)
    assert store.delete_session(sess2.session_id) is True
    assert sess2.session_id not in store._refresh_locks

    # Absolute TTL expiry blocks atomic get_and_touch_session even if updated_at is fresh
    sess3.created_at = time.time() - 10
    sess3.updated_at = time.time()
    assert store.get_and_touch_session(sess3.session_id) is None

    # Detached ephemeral lock for deleted/unknown/expired sessions (never leaks memory)
    ephemeral_unknown = store.get_refresh_lock("nonexistent-session-id")
    assert isinstance(ephemeral_unknown, asyncio.Lock)
    assert "nonexistent-session-id" not in store._refresh_locks
    ephemeral_deleted = store.get_refresh_lock(sess2.session_id)
    assert isinstance(ephemeral_deleted, asyncio.Lock)
    assert sess2.session_id not in store._refresh_locks


def test_auth_origin_parsing_payload_validation_and_email_verified_flag() -> None:
    # UserProfile.verified_email defaults to False
    default_user = UserProfile(id="u-def", email="def@example.com", name="Default")
    assert default_user.verified_email is False

    # _extract_origin_from_header handles malformed IPv6, invalid ports, and lowercases host
    assert _extract_origin_from_header("http://[::1") == ""
    assert _extract_origin_from_header("http://localhost:99999") == ""
    assert _extract_origin_from_header("http://localhost:0") == ""
    assert _extract_origin_from_header("HTTP://LOCALHOST:3000/login") == "http://localhost:3000"
    assert _extract_origin_from_header("https://[::1]:3000") == "https://[::1]:3000"

    # _parse_expires_in rejects bool and non-finite floats
    assert _parse_expires_in(True) is None
    assert _parse_expires_in(False) is None
    assert _parse_expires_in(float("nan")) is None
    assert _parse_expires_in(float("inf")) is None
    assert _parse_expires_in(3600) == 3600

    settings = _build_test_settings()
    store = SessionStore(secret_key=settings.session_secret_key)
    payload_case = {"kind": "email_verified_oidc"}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://auth.colab-agent.workers.dev/auth/exchange":
            if payload_case["kind"] == "bad_access_token":
                return httpx.Response(200, json={"access_token": 123, "expires_in": True})
            if payload_case["kind"] == "bad_refresh_token":
                return httpx.Response(
                    200,
                    json={"access_token": "ya29.ok", "refresh_token": {"bad": 1}, "expires_in": True},
                )
            return httpx.Response(
                200,
                json={"access_token": "ya29.oidc", "refresh_token": "1//oidc", "expires_in": True},
            )
        if str(request.url) == "https://www.googleapis.com/oauth2/v2/userinfo":
            if payload_case["kind"] == "bad_profile_types":
                return httpx.Response(
                    200,
                    json={"id": 123, "email": ["bad"], "picture": 456, "email_verified": True},
                )
            return httpx.Response(
                200,
                json={
                    "sub": "oidc-sub-1",
                    "email": "oidc@example.com",
                    "name": "OIDC User",
                    "email_verified": True,
                },
            )
        if str(request.url) == "https://auth.colab-agent.workers.dev/auth/refresh":
            if payload_case["kind"] == "refresh_bad_types":
                return httpx.Response(200, json={"access_token": ["bad"]})
            return httpx.Response(200, json={"access_token": "ya29.refreshed", "expires_in": True})
        return httpx.Response(404)

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_oauth_http_client] = lambda: async_client

    client = TestClient(app)

    # Malformed IPv6 Origin/Referer must NOT trigger HTTP 500
    malformed_login = client.get(
        "/auth/login?mode=json",
        headers={"Origin": "http://[::1", "Referer": "http://[::1/bad"},
    )
    assert malformed_login.status_code == 200

    # Non-string access_token / refresh_token / profile fields return 502 (never 500)
    for bad_kind in ("bad_access_token", "bad_refresh_token", "bad_profile_types"):
        payload_case["kind"] = bad_kind
        st = client.get("/auth/login?mode=json").json()["state"]
        resp = client.get(f"/auth/callback?exchange_code=c&state={st}")
        assert resp.status_code == 502

    # OIDC email_verified=True succeeds and bool expires_in is ignored safely
    payload_case["kind"] = "email_verified_oidc"
    st_ok = client.get("/auth/login?mode=json").json()["state"]
    ok_cb = client.get(
        f"/auth/callback?exchange_code=c&state={st_ok}",
        follow_redirects=False,
    )
    assert ok_cb.status_code == 302
    sid = ok_cb.cookies.get(settings.session_cookie_name)
    assert sid
    assert store.get_session(sid).token_expires_at is None  # type: ignore[union-attr]

    # /auth/refresh rejects non-string access_token with 502, and falls back to 3600 on bool expires_in
    payload_case["kind"] = "refresh_bad_types"
    assert client.post("/auth/refresh").status_code == 502

    payload_case["kind"] = "email_verified_oidc"
    ok_refresh = client.post("/auth/refresh")
    assert ok_refresh.status_code == 200
    assert ok_refresh.json()["expires_in"] == 3600
