from __future__ import annotations

import base64
import hashlib
import hmac
import math
import time
from typing import Literal, Optional
from urllib.parse import urlencode, urlparse, urlunparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse

from app.config import Settings, get_settings
from app.schemas.auth import (
    LogoutResponse,
    OAuthLoginUrlResponse,
    TokenRefreshResponse,
    UserProfile,
)
from app.services.http_client import managed_http_client
from app.services.session_store import (
    SessionData,
    SessionStore,
    clear_session_cookie,
    extract_session_id_from_request,
    get_session_store,
    reject_sid_in_query,
    require_authenticated_session,
    set_session_cookie,
)
from app.services.ws_manager import WebSocketManager, get_ws_manager

router = APIRouter(prefix="/auth", tags=["auth"])

GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
OAUTH_STATE_COOKIE_NAME = "colab_oauth_state"
OAUTH_STATE_COOKIE_MAX_AGE = 600
FORBIDDEN_TOKEN_QUERY_KEYS = frozenset({"access_token", "refresh_token", "id_token", "token"})
_LOOPBACK_HOSTS = ("localhost", "127.0.0.1")


def get_oauth_http_client() -> Optional[httpx.AsyncClient]:
    return None


def _extract_request_hostname(request: Request) -> str:
    raw_host = request.url.hostname
    if not raw_host:
        host_hdr = (request.headers.get("host") or "").strip()
        if host_hdr:
            try:
                raw_host = urlparse(f"//{host_hdr}").hostname
            except ValueError:
                raw_host = None
    return (raw_host or "").strip().lower()


def _extract_origin_from_header(raw_header: str) -> str:
    cleaned = raw_header.strip()
    if not cleaned:
        return ""
    try:
        parsed = urlparse(cleaned)
        port = parsed.port
    except ValueError:
        return ""

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https", "tauri") or not parsed.netloc:
        return ""
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return ""

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        return ""
    if port is not None and not (1 <= port <= 65535):
        return ""

    host_part = f"[{hostname}]" if ":" in hostname else hostname
    netloc = f"{host_part}:{port}" if port is not None else host_part
    return f"{scheme}://{netloc}"


def _parse_expires_in(value: object) -> Optional[int]:
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    ):
        return max(0, int(value))
    return None


def _resolve_loopback_targets(request: Request, settings: Settings) -> tuple[str, str]:
    """
    Preserve loopback host parity (localhost vs 127.0.0.1) for OAuth callback
    and frontend redirect while strictly enforcing the CORS origin allowlist.
    """
    redirect_uri = settings.local_auth_callback_url
    frontend_origin = settings.frontend_origin.rstrip("/")
    req_host = _extract_request_hostname(request)

    if req_host in _LOOPBACK_HOSTS:
        parsed_cb = urlparse(redirect_uri)
        cb_scheme = parsed_cb.scheme.lower()
        cb_host = (parsed_cb.hostname or "").lower()
        if (
            cb_scheme in ("http", "https")
            and cb_host in _LOOPBACK_HOSTS
            and parsed_cb.path == "/auth/callback"
        ):
            netloc = f"{req_host}:{parsed_cb.port}" if parsed_cb.port else req_host
            redirect_uri = urlunparse(parsed_cb._replace(netloc=netloc))

    allowed_cors = {origin.rstrip("/") for origin in settings.cors_origins}
    origin_hdr = _extract_origin_from_header(request.headers.get("origin") or "")
    referer_origin = _extract_origin_from_header(request.headers.get("referer") or "")

    if origin_hdr and origin_hdr in allowed_cors:
        frontend_origin = origin_hdr
    elif referer_origin and referer_origin in allowed_cors:
        frontend_origin = referer_origin

    # Enforce loopback host parity between redirect_uri (cookie host) and frontend_origin
    parsed_cb = urlparse(redirect_uri)
    cb_scheme = parsed_cb.scheme.lower()
    cb_host = (parsed_cb.hostname or "").lower()
    parsed_fe = urlparse(frontend_origin)
    fe_scheme = parsed_fe.scheme.lower()
    fe_host = (parsed_fe.hostname or "").lower()
    if (
        cb_scheme in ("http", "https")
        and cb_host in _LOOPBACK_HOSTS
        and fe_scheme in ("http", "https")
        and fe_host in _LOOPBACK_HOSTS
        and fe_host != cb_host
    ):
        candidate_netloc = f"{cb_host}:{parsed_fe.port}" if parsed_fe.port else cb_host
        candidate = f"{fe_scheme}://{candidate_netloc}"
        if candidate in allowed_cors:
            frontend_origin = candidate
        else:
            default_fe = settings.frontend_origin.rstrip("/")
            default_parsed = urlparse(default_fe)
            if (default_parsed.hostname or "").lower() == cb_host and default_fe in allowed_cors:
                frontend_origin = default_fe

    return redirect_uri, frontend_origin


def _pkce_code_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def build_auth_proxy_login_url(
    *,
    settings: Settings,
    state: str,
    code_verifier: str,
    redirect_uri: Optional[str] = None,
) -> str:
    proxy_login_url = f"{settings.auth_proxy_url.rstrip('/')}/auth/login"
    params = {
        "redirect_uri": redirect_uri or settings.local_auth_callback_url,
        "code_challenge": _pkce_code_challenge(code_verifier),
        "code_challenge_method": "S256",
        "state": state,
    }
    return f"{proxy_login_url}?{urlencode(params)}"


def _set_oauth_state_cookie(response: Response, state: str, settings: Settings) -> None:
    cookie_kwargs: dict[str, object] = {
        "key": OAUTH_STATE_COOKIE_NAME,
        "value": state,
        "httponly": True,
        "samesite": "lax",
        "secure": settings.cookie_secure,
        "path": "/auth",
        "max_age": OAUTH_STATE_COOKIE_MAX_AGE,
    }
    if settings.cookie_domain:
        cookie_kwargs["domain"] = settings.cookie_domain
    response.set_cookie(**cookie_kwargs)


def _clear_oauth_state_cookie(response: Response, settings: Settings) -> None:
    cookie_kwargs: dict[str, object] = {
        "key": OAUTH_STATE_COOKIE_NAME,
        "httponly": True,
        "samesite": "lax",
        "secure": settings.cookie_secure,
        "path": "/auth",
    }
    if settings.cookie_domain:
        cookie_kwargs["domain"] = settings.cookie_domain
    response.delete_cookie(**cookie_kwargs)


def _callback_error_response(
    status_code: int,
    detail: str,
    settings: Settings,
    *,
    clear_state_cookie: bool = True,
) -> JSONResponse:
    resp = JSONResponse(status_code=status_code, content={"detail": detail})
    if clear_state_cookie:
        _clear_oauth_state_cookie(resp, settings)
    return resp


@router.get(
    "/login",
    response_model=OAuthLoginUrlResponse,
    responses={302: {"description": "Redirect to Central Auth Proxy PKCE login endpoint"}},
)
async def auth_login(
    request: Request,
    response: Response,
    mode: Literal["redirect", "json"] = Query(default="redirect"),
    settings: Settings = Depends(get_settings),
    store: SessionStore = Depends(get_session_store),
) -> Response | OAuthLoginUrlResponse:
    reject_sid_in_query(request.query_params)

    redirect_uri, frontend_origin = _resolve_loopback_targets(request, settings)
    state_record = store.create_oauth_state(
        redirect_uri=redirect_uri,
        frontend_origin=frontend_origin,
    )
    authorization_url = build_auth_proxy_login_url(
        settings=settings,
        state=state_record.state,
        code_verifier=state_record.code_verifier,
        redirect_uri=redirect_uri,
    )

    if mode == "json":
        _set_oauth_state_cookie(response, state_record.state, settings)
        return OAuthLoginUrlResponse(
            authorization_url=authorization_url,
            state=state_record.state,
        )

    redirect = RedirectResponse(url=authorization_url, status_code=status.HTTP_302_FOUND)
    _set_oauth_state_cookie(redirect, state_record.state, settings)
    return redirect


@router.get("/callback")
async def auth_callback(
    request: Request,
    exchange_code: Optional[str] = Query(default=None),
    state: Optional[str] = Query(default=None),
    error: Optional[str] = Query(default=None),
    settings: Settings = Depends(get_settings),
    store: SessionStore = Depends(get_session_store),
    ws_manager: WebSocketManager = Depends(get_ws_manager),
    http_client: Optional[httpx.AsyncClient] = Depends(get_oauth_http_client),
) -> Response:
    reject_sid_in_query(request.query_params)

    for forbidden_key in FORBIDDEN_TOKEN_QUERY_KEYS:
        if forbidden_key in request.query_params:
            return _callback_error_response(
                status.HTTP_400_BAD_REQUEST,
                (
                    f"Raw OAuth token parameter '{forbidden_key}' is strictly forbidden in URL "
                    "query string. Use one-time PKCE exchange_code."
                ),
                settings,
                clear_state_cookie=False,
            )

    cookie_state = request.cookies.get(OAUTH_STATE_COOKIE_NAME)

    if error:
        state_matches = bool(
            cookie_state and state and hmac.compare_digest(cookie_state, state)
        )
        if state_matches and state:
            store.consume_oauth_state(state)
        return _callback_error_response(
            status.HTTP_400_BAD_REQUEST,
            f"Central Auth Proxy returned error: {error}",
            settings,
            clear_state_cookie=state_matches,
        )
    if not exchange_code or not state:
        return _callback_error_response(
            status.HTTP_400_BAD_REQUEST,
            "Missing 'exchange_code' or 'state' in auth callback.",
            settings,
            clear_state_cookie=False,
        )

    if not cookie_state or not hmac.compare_digest(cookie_state, state):
        return _callback_error_response(
            status.HTTP_400_BAD_REQUEST,
            "OAuth pre-login state cookie missing or mismatched (Login CSRF protection).",
            settings,
            clear_state_cookie=False,
        )

    state_record = store.consume_oauth_state(state)
    if state_record is None:
        return _callback_error_response(
            status.HTTP_400_BAD_REQUEST,
            "Invalid or expired OAuth CSRF state token.",
            settings,
        )

    exchange_url = f"{settings.auth_proxy_url.rstrip('/')}/auth/exchange"

    try:
        async with managed_http_client(http_client, timeout=20.0) as client:
            exchange_resp = await client.post(
                exchange_url,
                json={
                    "exchange_code": exchange_code,
                    "code_verifier": state_record.code_verifier,
                    "redirect_uri": state_record.redirect_uri or settings.local_auth_callback_url,
                },
            )
            if exchange_resp.status_code != 200:
                return _callback_error_response(
                    status.HTTP_502_BAD_GATEWAY,
                    f"Central Auth Proxy PKCE exchange failed ({exchange_resp.status_code}).",
                    settings,
                )

            token_payload = exchange_resp.json()
            if not isinstance(token_payload, dict):
                return _callback_error_response(
                    status.HTTP_502_BAD_GATEWAY,
                    "Central Auth Proxy exchange response must be a JSON object.",
                    settings,
                )
            access_token = token_payload.get("access_token")
            if not isinstance(access_token, str) or not access_token:
                return _callback_error_response(
                    status.HTTP_502_BAD_GATEWAY,
                    "Central Auth Proxy exchange response missing access_token.",
                    settings,
                )
            refresh_token = token_payload.get("refresh_token")
            if refresh_token is not None and not isinstance(refresh_token, str):
                return _callback_error_response(
                    status.HTTP_502_BAD_GATEWAY,
                    "Central Auth Proxy exchange response contained invalid refresh_token.",
                    settings,
                )

            userinfo_resp = await client.get(
                GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if userinfo_resp.status_code != 200:
                return _callback_error_response(
                    status.HTTP_502_BAD_GATEWAY,
                    f"Failed to fetch Google user profile ({userinfo_resp.status_code}).",
                    settings,
                )
            profile_data = userinfo_resp.json()
            if not isinstance(profile_data, dict):
                return _callback_error_response(
                    status.HTTP_502_BAD_GATEWAY,
                    "Google userinfo endpoint returned invalid JSON payload.",
                    settings,
                )

            raw_id = profile_data.get("id")
            if raw_id is None or raw_id == "":
                raw_id = profile_data.get("sub")
            raw_email = profile_data.get("email")
            raw_name = profile_data.get("name")
            raw_picture = profile_data.get("picture")
            if (
                not isinstance(raw_id, str)
                or not isinstance(raw_email, str)
                or (raw_picture is not None and not isinstance(raw_picture, str))
                or (raw_name is not None and not isinstance(raw_name, str))
            ):
                return _callback_error_response(
                    status.HTTP_502_BAD_GATEWAY,
                    "Google userinfo endpoint returned invalid profile field types.",
                    settings,
                )

            user = UserProfile(
                id=raw_id,
                email=raw_email,
                name=raw_name or raw_email or "Google User",
                picture=raw_picture,
                verified_email=(
                    profile_data.get("verified_email") is True
                    or profile_data.get("email_verified") is True
                ),
            )
    except (httpx.HTTPError, ValueError):
        return _callback_error_response(
            status.HTTP_502_BAD_GATEWAY,
            "Upstream error while completing Central Auth Proxy PKCE exchange.",
            settings,
        )

    if not user.id or not user.email:
        return _callback_error_response(
            status.HTTP_502_BAD_GATEWAY,
            "Incomplete Google user profile returned by userinfo endpoint.",
            settings,
        )
    if not user.verified_email:
        return _callback_error_response(
            status.HTTP_403_FORBIDDEN,
            "Google account email must be verified to sign in.",
            settings,
        )

    existing_sid = request.cookies.get(settings.session_cookie_name)
    if existing_sid:
        store.delete_session(existing_sid)
        await ws_manager.close_session_connections(existing_sid)

    session = store.create_session(
        user=user,
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=_parse_expires_in(token_payload.get("expires_in")),
        llama_server_url=settings.llama_server_base_url,
    )

    # Redirect cleanly to frontend origin with NO token or sid in URL
    target_origin = (state_record.frontend_origin or settings.frontend_origin).rstrip("/")
    redirect = RedirectResponse(
        url=f"{target_origin}/",
        status_code=status.HTTP_302_FOUND,
    )
    set_session_cookie(redirect, session.session_id, settings)
    _clear_oauth_state_cookie(redirect, settings)
    return redirect


@router.get("/me", response_model=UserProfile)
async def auth_me(
    session: SessionData = Depends(require_authenticated_session),
) -> UserProfile:
    return session.user


@router.post("/refresh", response_model=TokenRefreshResponse)
async def auth_refresh(
    session: SessionData = Depends(require_authenticated_session),
    settings: Settings = Depends(get_settings),
    store: SessionStore = Depends(get_session_store),
    http_client: Optional[httpx.AsyncClient] = Depends(get_oauth_http_client),
) -> TokenRefreshResponse:
    prior_access_token = session.get_access_token()
    prior_expires_at = session.token_expires_at

    async with store.get_refresh_lock(session.session_id):
        current_session = store.get_session(session.session_id)
        if current_session is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Session expired or signed out. Please sign in again.",
            )

        current_access_token = current_session.get_access_token()
        if current_access_token != prior_access_token or (
            current_session.token_expires_at is not None
            and current_session.token_expires_at != prior_expires_at
        ):
            remaining_ttl = (
                max(0, int(current_session.token_expires_at - time.time()))
                if current_session.token_expires_at is not None
                else 3600
            )
            return TokenRefreshResponse(
                ok=True,
                expires_in=remaining_ttl,
                refreshed_at=current_session.updated_at,
                message="Access token already refreshed",
            )

        refresh_token = current_session.get_refresh_token()
        if not refresh_token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="No refresh token stored in encrypted session. Please sign in again.",
            )

        refresh_url = f"{settings.auth_proxy_url.rstrip('/')}/auth/refresh"
        try:
            async with managed_http_client(http_client, timeout=20.0) as client:
                resp = await client.post(
                    refresh_url,
                    json={"refresh_token": refresh_token},
                )
        except httpx.HTTPError:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Failed to reach Central Auth Proxy during token refresh.",
            )

        if resp.status_code == 401:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Refresh token was rejected by Central Auth Proxy. Please sign in again.",
            )
        if resp.status_code != 200:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Central Auth Proxy token refresh failed ({resp.status_code}).",
            )

        try:
            payload = resp.json()
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Central Auth Proxy refresh endpoint returned malformed JSON.",
            )

        if not isinstance(payload, dict):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Central Auth Proxy refresh endpoint returned invalid JSON payload.",
            )

        new_access_token = payload.get("access_token")
        if not isinstance(new_access_token, str) or not new_access_token:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Central Auth Proxy refresh response missing access_token.",
            )

        new_refresh_token = payload.get("refresh_token")
        if new_refresh_token is not None and not isinstance(new_refresh_token, str):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Central Auth Proxy refresh response contained invalid refresh_token.",
            )

        parsed_expires = _parse_expires_in(payload.get("expires_in"))
        expires_in = parsed_expires if parsed_expires is not None else 3600
        refreshed_at = time.time()

        updated = store.update_tokens(
            session.session_id,
            access_token=new_access_token,
            refresh_token=new_refresh_token,
            expires_in=expires_in,
        )
        if updated is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Session was terminated during token refresh. Please sign in again.",
            )

        return TokenRefreshResponse(
            ok=True,
            expires_in=expires_in,
            refreshed_at=refreshed_at,
            message="Access token refreshed via Central Auth Proxy",
        )


@router.post("/logout", response_model=LogoutResponse)
async def auth_logout(
    request: Request,
    response: Response,
    settings: Settings = Depends(get_settings),
    store: SessionStore = Depends(get_session_store),
    ws_manager: WebSocketManager = Depends(get_ws_manager),
) -> LogoutResponse:
    session_id = extract_session_id_from_request(request, settings)
    store.delete_session(session_id)
    if session_id:
        await ws_manager.close_session_connections(session_id)
    clear_session_cookie(response, settings)
    return LogoutResponse(ok=True, message="Signed out successfully")
