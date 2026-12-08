from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager, suppress
from typing import Any, AsyncIterator, Optional
from urllib.parse import urlparse

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import Settings, get_settings
from app.routers import auth, drive, models, runtime, ws
from app.schemas.ws import IdleWarning25mEvent, RuntimeAutoClosedEvent
from app.services.colab_bridge import get_colab_bridge
from app.services.drive_service import ensure_valid_access_token
from app.services.http_client import close_http_client, init_http_client
from app.services.session_store import get_session_store
from app.services.ws_manager import get_ws_manager

logger = logging.getLogger(__name__)

_ALLOWED_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1", "testserver"})
_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("Cache-Control", "no-store"),
    ("Pragma", "no-cache"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
)


def _is_allowed_host(host_header: str) -> bool:
    raw = host_header.strip()
    if (
        not raw
        or "@" in raw
        or "/" in raw
        or "\\" in raw
        or "?" in raw
        or "#" in raw
        or ";" in raw
        or "," in raw
        or any(ch.isspace() for ch in raw)
    ):
        return False
    try:
        parsed = urlparse(f"//{raw}")
    except ValueError:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.path or parsed.params or parsed.query or parsed.fragment:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    hostname = (parsed.hostname or "").lower().rstrip(".")
    return hostname in _ALLOWED_HOSTNAMES


class SecurityHardeningMiddleware:
    """
    ASGI middleware enforcing:
      1. Loopback/TestClient Host header allowlist (DNS rebinding defense).
      2. CSRF Origin / Sec-Fetch-Site protection on state-changing HTTP methods.
      3. Strict security headers on every HTTP response.
    """

    def __init__(self, app: ASGIApp, *, allowed_origins: list[str]) -> None:
        self.app = app
        self._allowed_origins = {o.strip().rstrip("/") for o in allowed_origins}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        headers: dict[str, str] = {}
        duplicate_headers: set[str] = set()
        for raw_k, raw_v in scope.get("headers") or ():
            key = raw_k.decode("latin-1").lower()
            if key in headers:
                duplicate_headers.add(key)
            else:
                headers[key] = raw_v.decode("latin-1")

        host_header = headers.get("host", "")
        if "host" in duplicate_headers or not _is_allowed_host(host_header):
            if scope_type == "websocket":
                await send({"type": "websocket.close", "code": 4403})
                return
            detail = "Duplicate Host header." if "host" in duplicate_headers else "Invalid Host header."
            resp = JSONResponse(
                status_code=400,
                content={"detail": detail},
                headers=dict(_SECURITY_HEADERS),
            )
            await resp(scope, receive, send)
            return

        if scope_type == "websocket" and "origin" in duplicate_headers:
            await send({"type": "websocket.close", "code": 4403})
            return

        if scope_type == "http":
            method = str(scope.get("method", "GET")).upper()
            path = str(scope.get("path", "")).rstrip("/") or "/"
            if method in _STATE_CHANGING_METHODS and path != "/runtime/idle-signal":
                if "origin" in duplicate_headers:
                    resp = JSONResponse(
                        status_code=403,
                        content={"detail": "Duplicate Origin header."},
                        headers=dict(_SECURITY_HEADERS),
                    )
                    await resp(scope, receive, send)
                    return

                origin_raw = headers.get("origin")
                origin = origin_raw.strip().rstrip("/") if origin_raw is not None else None
                sec_fetch_site = headers.get("sec-fetch-site", "").strip().lower()

                if origin is not None and origin not in self._allowed_origins:
                    resp = JSONResponse(
                        status_code=403,
                        content={"detail": "Forbidden Origin header."},
                        headers=dict(_SECURITY_HEADERS),
                    )
                    await resp(scope, receive, send)
                    return

                if sec_fetch_site == "cross-site" and not (
                    origin is not None and origin in self._allowed_origins
                ):
                    resp = JSONResponse(
                        status_code=403,
                        content={"detail": "Forbidden cross-site request."},
                        headers=dict(_SECURITY_HEADERS),
                    )
                    await resp(scope, receive, send)
                    return

            async def send_with_security_headers(message: Message) -> None:
                if message["type"] == "http.response.start":
                    hdrs = MutableHeaders(scope=message)
                    for header_name, header_val in _SECURITY_HEADERS:
                        if header_name not in hdrs:
                            hdrs[header_name] = header_val
                await send(message)

            await self.app(scope, receive, send_with_security_headers)
            return

        await self.app(scope, receive, send)


def _resolve_dep(application: FastAPI, dep_fn: Any) -> Any:
    override = application.dependency_overrides.get(dep_fn)
    if override is not None:
        return override()
    return dep_fn()


async def _stop_expired_session_runtime(
    session: Any,
    *,
    settings: Settings,
    store: Any,
    ws_manager: Any,
    bridge: Any,
) -> None:
    runtime_sid = getattr(session, "runtime_session_id", None)
    if not runtime_sid:
        return
    try:
        token = await ensure_valid_access_token(
            session=session,
            settings=settings,
            store=store,
        )
    except Exception as exc:
        logger.warning(
            "Failed to refresh OAuth token stopping pruned expired session %s: %s",
            runtime_sid,
            exc,
        )
        token = session.get_access_token()

    try:
        await bridge.stop_runtime(
            access_token=token,
            runtime_session_id=runtime_sid,
            runtime_endpoint=session.runtime_endpoint,
        )
    except Exception as exc:
        logger.warning(
            "Failed stopping Colab runtime %s for expired session: %s",
            runtime_sid,
            exc,
        )

    await ws_manager.close_session_connections(
        session.session_id,
        code=4401,
        reason="Session expired",
    )
    session.runtime_session_id = None
    session.gpu = None
    session.system_ram_total_gb = None
    session.active_model_id = None
    session.llama_server_healthy = False
    session.runtime_state = "disconnected"


async def check_idle_sessions_once(application: FastAPI) -> None:
    """Inspect active runtime sessions for 25m warning and 30m auto-close deadlines."""
    settings: Settings = _resolve_dep(application, get_settings)
    store = _resolve_dep(application, get_session_store)
    ws_manager = _resolve_dep(application, get_ws_manager)
    bridge = _resolve_dep(application, get_colab_bridge)

    active_sessions = store.list_active_sessions()
    drain_fn = getattr(store, "drain_expired_runtime_sessions", None)
    if callable(drain_fn):
        for expired_session in drain_fn():
            await _stop_expired_session_runtime(
                expired_session,
                settings=settings,
                store=store,
                ws_manager=ws_manager,
                bridge=bridge,
            )

    lock_getter = getattr(store, "get_lifecycle_lock", None)
    for session in active_sessions:
        lock = lock_getter(session.session_id) if callable(lock_getter) else asyncio.Lock()
        async with lock:
            if not session.runtime_session_id:
                continue
            if session.runtime_state not in ("running", "warning_25m"):
                continue

            now = time.time()
            idle_seconds = max(0, int(now - session.last_activity_ts))
            remaining_seconds = max(0, settings.watchdog_shutdown_seconds - idle_seconds)

            if idle_seconds >= settings.watchdog_shutdown_seconds:
                runtime_sid = session.runtime_session_id
                try:
                    token = await ensure_valid_access_token(
                        session=session,
                        settings=settings,
                        store=store,
                    )
                except Exception as exc:
                    logger.warning(
                        "Backend watchdog failed to refresh OAuth token before stopping runtime %s: %s",
                        runtime_sid,
                        exc,
                    )
                    token = session.get_access_token()

                try:
                    await bridge.stop_runtime(
                        access_token=token,
                        runtime_session_id=runtime_sid,
                        runtime_endpoint=session.runtime_endpoint,
                    )
                except Exception as exc:
                    logger.warning(
                        "Backend watchdog failed stopping Colab runtime %s: %s",
                        runtime_sid,
                        exc,
                    )

                if session.runtime_session_id != runtime_sid:
                    continue

                await ws_manager.cancel_session_turn(session.session_id)
                ws_manager.cancel_session_approvals(session.session_id)
                session.runtime_state = "auto_closed"
                session.warning_active = False
                session.llama_server_healthy = False
                session.runtime_session_id = None
                session.gpu = None
                session.system_ram_total_gb = None
                session.active_model_id = None
                session.runtime_message = (
                    "Runtime automatically unassigned after 30 minutes of inactivity."
                )

                await ws_manager.broadcast_event(
                    RuntimeAutoClosedEvent(
                        idle_seconds=idle_seconds,
                        saved_notebook_path=None,
                        saved_log_path=None,
                        reason=(
                            "GPU runtime automatically closed after 30 minutes of inactivity "
                            "to preserve compute units."
                        ),
                    ),
                    session_id=session.session_id,
                )
            elif idle_seconds >= settings.watchdog_warning_seconds and not session.warning_active:
                session.runtime_state = "warning_25m"
                session.warning_active = True
                session.runtime_message = (
                    "25 minutes of inactivity reached. Extend session or GPU will close at 30m."
                )
                await ws_manager.broadcast_event(
                    IdleWarning25mEvent(
                        idle_seconds=idle_seconds,
                        remaining_seconds=remaining_seconds,
                        message=(
                            "No activity for 25 minutes. Click 'Extend Session' within 5 minutes "
                            "to keep your GPU runtime alive."
                        ),
                    ),
                    session_id=session.session_id,
                )


async def watchdog_monitor_loop(
    application: FastAPI,
    poll_interval_seconds: float = 15.0,
) -> None:
    while True:
        await asyncio.sleep(poll_interval_seconds)
        try:
            await check_idle_sessions_once(application)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Backend watchdog monitor check failed: %s", exc)


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    init_http_client()
    watchdog_task = asyncio.create_task(watchdog_monitor_loop(application, poll_interval_seconds=15.0))
    try:
        yield
    finally:
        watchdog_task.cancel()
        with suppress(asyncio.CancelledError):
            await watchdog_task
        await close_http_client()


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    cfg = settings or get_settings()

    application = FastAPI(
        title="Colab Agent IDE Backend",
        version="2.0.0",
        description=(
            "FastAPI backend for Colab Agent IDE v2.0 with Central Auth Proxy "
            "(Zero Client Secret PKCE), Fernet-encrypted local sessions, Google Drive API v3, "
            "Colab MCP/CLI execution bridge, dynamic VRAM catalog, and autonomous "
            "llama-server streaming agent."
        ),
        lifespan=lifespan,
    )

    if settings is not None:
        application.dependency_overrides[get_settings] = lambda: cfg

    application.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Accept",
            "Origin",
            "X-Requested-With",
            "X-Watchdog-Secret",
        ],
    )

    application.add_middleware(
        SecurityHardeningMiddleware,
        allowed_origins=cfg.cors_origins,
    )

    @application.get("/health", tags=["system"])
    async def health_check() -> dict[str, str]:
        return {
            "status": "ok",
            "service": "colab-agent-ide-backend",
            "version": "2.0.0",
        }

    application.include_router(auth.router)
    application.include_router(drive.router)
    application.include_router(runtime.router)
    application.include_router(models.router)
    application.include_router(ws.router)

    return application


app = create_app()
