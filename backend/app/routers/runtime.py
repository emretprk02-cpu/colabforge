from __future__ import annotations

import asyncio
import hmac
import logging
import time
from typing import Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status

from app.config import Settings, get_settings
from app.schemas.runtime import (
    HeartbeatRequest,
    HeartbeatResponse,
    IdleSignalAck,
    IdleSignalRequest,
    RuntimeSpecsResponse,
    RuntimeStartRequest,
    RuntimeStatusResponse,
    RuntimeStopResponse,
)
from app.schemas.ws import IdleWarning25mEvent, RuntimeAutoClosedEvent, RuntimeMetricsEvent
from app.services.colab_bridge import (
    ColabBridge,
    ColabBridgeError,
    ColabRuntimeUnavailableError,
    get_colab_bridge,
)
from app.services.drive_service import ensure_valid_access_token
from app.services.session_store import (
    SessionData,
    SessionStore,
    get_session_store,
    require_authenticated_session,
)
from app.services.ws_manager import WebSocketManager, get_ws_manager

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/runtime", tags=["runtime"])

_SESSION_START_LOCKS: dict[str, asyncio.Lock] = {}


def _get_session_start_lock(session_id: str) -> asyncio.Lock:
    return _SESSION_START_LOCKS.setdefault(session_id, asyncio.Lock())


def _compute_idle_metrics(
    session: SessionData,
    settings: Settings,
) -> tuple[int, int]:
    now = time.time()
    idle_seconds = max(0, int(now - session.last_activity_ts))
    remaining_seconds = max(0, settings.watchdog_shutdown_seconds - idle_seconds)
    return idle_seconds, remaining_seconds


def _build_runtime_status(
    session: SessionData,
    settings: Settings,
) -> RuntimeStatusResponse:
    idle_seconds, remaining_seconds = _compute_idle_metrics(session, settings)
    return RuntimeStatusResponse(
        session_id=session.runtime_session_id,
        state=session.runtime_state,
        gpu=session.gpu,
        system_ram_total_gb=session.system_ram_total_gb,
        active_model_id=session.active_model_id,
        llama_server_healthy=session.llama_server_healthy,
        llama_server_url=session.llama_server_url or settings.llama_server_base_url,
        idle_seconds=idle_seconds,
        remaining_seconds=remaining_seconds,
        warning_active=session.warning_active,
        last_activity_ts=session.last_activity_ts,
        message=session.runtime_message,
    )


_PLACEHOLDER_SECRET_PREFIXES = (
    "change-this-",
    "replace-with-",
    "your-",
    "example-",
)


def _is_unconfigured_watchdog_secret(value: str) -> bool:
    cleaned = value.strip()
    if not cleaned:
        return True
    lowered = cleaned.lower()
    return any(lowered.startswith(prefix) for prefix in _PLACEHOLDER_SECRET_PREFIXES)


def _verify_watchdog_secret(
    settings: Settings,
    x_watchdog_secret: Optional[str],
    authorization: Optional[str],
) -> None:
    expected = settings.watchdog_shared_secret.strip()
    if _is_unconfigured_watchdog_secret(expected):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="WATCHDOG_SHARED_SECRET is not securely configured on the backend.",
        )

    presented: Optional[str] = None
    if x_watchdog_secret:
        presented = x_watchdog_secret.strip()
    elif authorization and authorization.lower().startswith("bearer "):
        presented = authorization[7:].strip()

    if not presented or not hmac.compare_digest(presented, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing watchdog authentication secret.",
        )


def _resolve_backend_callback_url(request: Request, settings: Settings) -> str:
    parsed = urlparse(settings.local_auth_callback_url)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return str(request.base_url).rstrip("/")


@router.get("/specs", response_model=RuntimeSpecsResponse)
async def get_runtime_specs(
    session: SessionData = Depends(require_authenticated_session),
    settings: Settings = Depends(get_settings),
    store: SessionStore = Depends(get_session_store),
    bridge: ColabBridge = Depends(get_colab_bridge),
) -> RuntimeSpecsResponse:
    token = await ensure_valid_access_token(
        session=session,
        settings=settings,
        store=store,
    )
    try:
        return await bridge.list_runtime_specs(
            access_token=token,
            runtime_endpoint=session.runtime_endpoint,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except ColabBridgeError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc


@router.post("/start", response_model=RuntimeStatusResponse)
async def start_runtime(
    request: Request,
    payload: RuntimeStartRequest = RuntimeStartRequest(),
    session: SessionData = Depends(require_authenticated_session),
    settings: Settings = Depends(get_settings),
    store: SessionStore = Depends(get_session_store),
    bridge: ColabBridge = Depends(get_colab_bridge),
    ws_manager: WebSocketManager = Depends(get_ws_manager),
) -> RuntimeStatusResponse:
    lock = _get_session_start_lock(session.session_id)
    async with lock:
        session.runtime_state = "starting"
        session.notebook_id = payload.notebook_id
        session.runtime_message = "Connecting to Google Colab GPU runtime..."

        token = await ensure_valid_access_token(
            session=session,
            settings=settings,
            store=store,
        )

        try:
            result = await bridge.start_runtime(
                access_token=token,
                notebook_id=payload.notebook_id,
                runtime_endpoint=payload.runtime_endpoint,
                accelerator=payload.accelerator,
                shape=payload.shape,
            )
        except ValueError as exc:
            session.runtime_state = "disconnected"
            session.runtime_message = str(exc)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        except ColabRuntimeUnavailableError as exc:
            session.runtime_state = "error"
            session.runtime_message = exc.user_message
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.user_message,
            ) from exc
        except ColabBridgeError as exc:
            session.runtime_state = "error"
            session.runtime_message = str(exc)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=str(exc),
            ) from exc

        now = time.time()
        session.runtime_session_id = result.runtime_session_id
        session.runtime_endpoint = result.endpoint
        session.gpu = result.gpu
        session.system_ram_total_gb = result.system_ram_total_gb
        session.runtime_state = "running"
        session.warning_active = False
        session.last_activity_ts = now
        base_msg = f"Connected to {result.gpu.name} ({result.gpu.vram_total_gb:.2f} GB VRAM"
        if result.system_ram_total_gb is not None:
            base_msg += f" · {result.system_ram_total_gb:.1f} GB RAM"
        base_msg += ")"
        session.runtime_message = (
            f"{result.fallback_notice} — {base_msg}" if result.fallback_notice else base_msg
        )

        try:
            await bridge.touch_activity_file(
                access_token=token,
                runtime_session_id=result.runtime_session_id,
                timestamp=now,
                runtime_endpoint=result.endpoint,
            )
        except Exception as exc:
            logger.warning("Could not initialize /tmp/agent_last_activity.ts on Colab: %s", exc)

        try:
            backend_callback_url = _resolve_backend_callback_url(request, settings)
            boot_res = await bridge.bootstrap_runtime_scripts(
                access_token=token,
                runtime_session_id=result.runtime_session_id,
                backend_callback_url=backend_callback_url,
                watchdog_secret=settings.watchdog_shared_secret,
                runtime_endpoint=result.endpoint,
            )
            if boot_res.exit_code != 0 or boot_res.timed_out:
                err_detail = boot_res.stderr.strip() or boot_res.stdout.strip() or boot_res.status
                logger.warning(
                    "Bootstrap runtime scripts returned exit=%s: %s",
                    boot_res.exit_code,
                    err_detail,
                )
                session.runtime_message = (
                    f"{session.runtime_message} (Warning: runtime script bootstrap failed: {err_detail})"
                )
        except Exception as exc:
            logger.warning(
                "Non-fatal warning: could not bootstrap runtime scripts/watchdog on Colab: %s",
                exc,
            )
            session.runtime_message = (
                f"{session.runtime_message} (Warning: runtime script bootstrap failed: {exc})"
            )

        session.llama_server_healthy = await bridge.check_llama_server_health(
            session.llama_server_url or settings.llama_server_base_url
        )

        await ws_manager.broadcast_event(
            RuntimeMetricsEvent(
                gpu_name=result.gpu.name,
                vram_total_gb=result.gpu.vram_total_gb,
                vram_used_gb=result.gpu.vram_used_gb,
                vram_free_gb=result.gpu.vram_free_gb,
                idle_seconds=0,
                remaining_seconds=settings.watchdog_shutdown_seconds,
            ),
            session_id=session.session_id,
        )
        return _build_runtime_status(session, settings)


@router.post("/stop", response_model=RuntimeStopResponse)
async def stop_runtime(
    session: SessionData = Depends(require_authenticated_session),
    settings: Settings = Depends(get_settings),
    store: SessionStore = Depends(get_session_store),
    bridge: ColabBridge = Depends(get_colab_bridge),
    ws_manager: WebSocketManager = Depends(get_ws_manager),
) -> RuntimeStopResponse:
    session.runtime_state = "stopping"
    ws_manager.cancel_session_approvals(session.session_id)
    if session.runtime_session_id:
        token = await ensure_valid_access_token(
            session=session,
            settings=settings,
            store=store,
        )
        await bridge.stop_runtime(
            access_token=token,
            runtime_session_id=session.runtime_session_id,
            runtime_endpoint=session.runtime_endpoint,
        )

    session.runtime_session_id = None
    session.runtime_state = "disconnected"
    session.gpu = None
    session.system_ram_total_gb = None
    session.active_model_id = None
    session.llama_server_healthy = False
    session.warning_active = False
    session.runtime_message = "Runtime unassigned cleanly"
    return RuntimeStopResponse(
        ok=True,
        state="disconnected",
        message="Runtime unassigned cleanly",
    )


@router.get("/status", response_model=RuntimeStatusResponse)
async def runtime_status(
    session: SessionData = Depends(require_authenticated_session),
    settings: Settings = Depends(get_settings),
    bridge: ColabBridge = Depends(get_colab_bridge),
) -> RuntimeStatusResponse:
    if session.runtime_session_id and session.runtime_state in ("running", "warning_25m"):
        session.llama_server_healthy = await bridge.check_llama_server_health(
            session.llama_server_url or settings.llama_server_base_url
        )
    return _build_runtime_status(session, settings)


@router.post("/heartbeat", response_model=HeartbeatResponse)
async def runtime_heartbeat(
    payload: HeartbeatRequest = HeartbeatRequest(),
    session: SessionData = Depends(require_authenticated_session),
    settings: Settings = Depends(get_settings),
    store: SessionStore = Depends(get_session_store),
    bridge: ColabBridge = Depends(get_colab_bridge),
    ws_manager: WebSocketManager = Depends(get_ws_manager),
) -> HeartbeatResponse:
    now = time.time()
    session.last_activity_ts = now
    session.warning_active = False
    if session.runtime_state == "warning_25m":
        session.runtime_state = "running"
    session.runtime_message = f"Activity heartbeat received ({payload.source})"

    if session.runtime_session_id:
        try:
            token = await ensure_valid_access_token(
                session=session,
                settings=settings,
                store=store,
            )
            await bridge.touch_activity_file(
                access_token=token,
                runtime_session_id=session.runtime_session_id,
                timestamp=now,
                runtime_endpoint=session.runtime_endpoint,
            )
        except Exception as exc:
            logger.warning("Failed to refresh /tmp/agent_last_activity.ts on Colab: %s", exc)

    if session.gpu is not None:
        await ws_manager.broadcast_event(
            RuntimeMetricsEvent(
                gpu_name=session.gpu.name,
                vram_total_gb=session.gpu.vram_total_gb,
                vram_used_gb=session.gpu.vram_used_gb,
                vram_free_gb=session.gpu.vram_free_gb,
                idle_seconds=0,
                remaining_seconds=settings.watchdog_shutdown_seconds,
            ),
            session_id=session.session_id,
        )

    return HeartbeatResponse(
        ok=True,
        last_activity_ts=now,
        idle_seconds=0,
        remaining_seconds=settings.watchdog_shutdown_seconds,
    )


def _resolve_idle_signal_targets(
    payload: IdleSignalRequest,
    store: SessionStore,
) -> list[SessionData]:
    if payload.session_id:
        sess = store.get_session(payload.session_id)
        return [sess] if sess is not None else []

    active_sessions = store.list_active_sessions()
    if payload.runtime_session_id:
        return [s for s in active_sessions if s.runtime_session_id == payload.runtime_session_id]

    runtime_active = [
        s
        for s in active_sessions
        if s.runtime_session_id or s.runtime_state in ("running", "warning_25m", "starting")
    ]
    if len(runtime_active) > 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Ambiguous idle-signal target: multiple active runtime sessions exist; "
                "specify session_id or runtime_session_id."
            ),
        )
    return runtime_active


@router.post("/idle-signal", response_model=IdleSignalAck)
async def runtime_idle_signal(
    payload: IdleSignalRequest,
    x_watchdog_secret: Optional[str] = Header(default=None, alias="X-Watchdog-Secret"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
    settings: Settings = Depends(get_settings),
    store: SessionStore = Depends(get_session_store),
    ws_manager: WebSocketManager = Depends(get_ws_manager),
) -> IdleSignalAck:
    _verify_watchdog_secret(settings, x_watchdog_secret, authorization)

    targets = _resolve_idle_signal_targets(payload, store)

    if payload.event == "idle_warning_25m":
        event = IdleWarning25mEvent(
            idle_seconds=payload.idle_seconds,
            remaining_seconds=payload.remaining_seconds,
            message=(
                payload.reason
                or "No activity for 25 minutes. Click 'Extend Session' within 5 minutes to keep your GPU runtime alive."
            ),
        )
        broadcasted = 0
        for sess in targets:
            if sess.runtime_state in ("running", "warning_25m"):
                sess.runtime_state = "warning_25m"
                sess.warning_active = True
                sess.runtime_message = (
                    "25 minutes of inactivity reached. Extend session or GPU will close at 30m."
                )
            broadcasted += await ws_manager.broadcast_event(event, session_id=sess.session_id)
        return IdleSignalAck(ok=True, broadcasted_clients=broadcasted)

    # runtime_auto_closed
    close_event = RuntimeAutoClosedEvent(
        idle_seconds=payload.idle_seconds,
        saved_notebook_path=payload.saved_notebook_path,
        saved_log_path=payload.saved_log_path,
        reason=(
            payload.reason
            or "GPU runtime automatically closed after 30 minutes of inactivity to preserve compute units."
        ),
    )
    broadcasted = 0
    for sess in targets:
        if sess.runtime_state in ("running", "warning_25m", "starting"):
            sess.runtime_state = "auto_closed"
            sess.warning_active = False
            sess.llama_server_healthy = False
            sess.runtime_session_id = None
            sess.system_ram_total_gb = None
            sess.active_model_id = None
            sess.runtime_message = (
                payload.reason or "Runtime automatically unassigned after 30 minutes of inactivity."
            )
        ws_manager.cancel_session_approvals(sess.session_id)
        broadcasted += await ws_manager.broadcast_event(close_event, session_id=sess.session_id)
    return IdleSignalAck(ok=True, broadcasted_clients=broadcasted)
