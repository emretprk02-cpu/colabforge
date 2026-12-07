from __future__ import annotations

import base64
import hashlib
import hmac
import time
from typing import Literal, Optional
from urllib.parse import urlencode, urlparse, urlunparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import RedirectResponse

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
            raw_host = host_hdr.split(":", 1)[0]
    return (raw_host or "").strip().lower()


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

    origin_hdr = (request.headers.get("origin") or "").strip().rstrip("/")
    allowed_cors = {origin.rstrip("/") for origin in settings.cors_origins}
    if origin_hdr and origin_hdr in allowed_cors:
        frontend_origin = origin_hdr
    elif req_host in _LOOPBACK_HOSTS:
        parsed_fe = urlparse(frontend_origin)
        fe_scheme = parsed_fe.scheme.lower()
        fe_host = (parsed_fe.hostname or "").lower()
        if fe_scheme == "http" and fe_host in _LOOPBACK_HOSTS:
            candidate_netloc = f"{req_host}:{parsed_fe.port}" if parsed_fe.port else req_host
            candidate = f"http://{candidate_netloc}"
            if candidate in allowed_cors:
                frontend_origin = candidate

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
    http_client: Optional[httpx.AsyncClient] = Depends(get_oauth_http_client),
) -> RedirectResponse:
    reject_sid_in_query(request.query_params)

    for forbidden_key in FORBIDDEN_TOKEN_QUERY_KEYS:
        if forbidden_key in request.query_params:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Raw OAuth token parameter '{forbidden_key}' is strictly forbidden in URL "
                    "query string. Use one-time PKCE exchange_code."
                ),
            )

    if error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Central Auth Proxy returned error: {error}",
        )
    if not exchange_code or not state:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing 'exchange_code' or 'state' in auth callback.",
        )

    cookie_state = request.cookies.get(OAUTH_STATE_COOKIE_NAME)
    if not cookie_state or not hmac.compare_digest(cookie_state, state):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="OAuth pre-login state cookie missing or mismatched (Login CSRF protection).",
        )

    state_record = store.consume_oauth_state(state)
    if state_record is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired OAuth CSRF state token.",
        )

    exchange_url = f"{settings.auth_proxy_url.rstrip('/')}/auth/exchange"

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
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Central Auth Proxy PKCE exchange failed ({exchange_resp.status_code}).",
            )

        token_payload = exchange_resp.json()
        access_token = token_payload.get("access_token")
        if not access_token:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Central Auth Proxy exchange response missing access_token.",
            )

        userinfo_resp = await client.get(
            GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if userinfo_resp.status_code != 200:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Failed to fetch Google user profile ({userinfo_resp.status_code}).",
            )
        profile_data = userinfo_resp.json()

    user = UserProfile(
        id=str(profile_data.get("id") or profile_data.get("sub") or ""),
        email=str(profile_data.get("email", "")),
        name=str(profile_data.get("name") or profile_data.get("email", "Google User")),
        picture=profile_data.get("picture"),
        verified_email=bool(profile_data.get("verified_email", True)),
    )
    if not user.id or not user.email:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Incomplete Google user profile returned by userinfo endpoint.",
        )

    expires_in = token_payload.get("expires_in")
    session = store.create_session(
        user=user,
        access_token=access_token,
        refresh_token=token_payload.get("refresh_token"),
        expires_in=int(expires_in) if isinstance(expires_in, (int, float)) else None,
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
    refresh_token = session.get_refresh_token()
    if not refresh_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No refresh token stored in encrypted session. Please sign in again.",
        )

    refresh_url = f"{settings.auth_proxy_url.rstrip('/')}/auth/refresh"
    async with managed_http_client(http_client, timeout=20.0) as client:
        resp = await client.post(
            refresh_url,
            json={"refresh_token": refresh_token},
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

    payload = resp.json()
    new_access_token = payload.get("access_token")
    if not new_access_token:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Central Auth Proxy refresh response missing access_token.",
        )

    raw_expires = payload.get("expires_in", 3600)
    expires_in = max(0, int(raw_expires)) if isinstance(raw_expires, (int, float)) else 3600
    refreshed_at = time.time()

    store.update_tokens(
        session.session_id,
        access_token=new_access_token,
        refresh_token=payload.get("refresh_token"),
        expires_in=expires_in,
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
) -> LogoutResponse:
    session_id = extract_session_id_from_request(request, settings)
    store.delete_session(session_id)
    clear_session_cookie(response, settings)
    return LogoutResponse(ok=True, message="Signed out successfully")
