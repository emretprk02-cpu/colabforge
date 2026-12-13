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
    ColabSubscriptionResponse,
    ExternalRuntimesResponse,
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
    _classify_mcp_error_reason,
    get_colab_bridge,
    validate_accelerator,
    validate_notebook_id,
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

REMOTE_LLAMA_HEALTH_CACHE_SECONDS = 120.0

_FALLBACK_LIFECYCLE_LOCKS: dict[str, asyncio.Lock] = {}


def _get_session_lifecycle_lock(store: SessionStore, session_id: str) -> asyncio.Lock:
    getter = getattr(store, "get_lifecycle_lock", None)
    if callable(getter):
        lock = getter(session_id)
        if isinstance(lock, asyncio.Lock):
            return lock
    return _FALLBACK_LIFECYCLE_LOCKS.setdefault(session_id, asyncio.Lock())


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


@router.get("/subscription", response_model=ColabSubscriptionResponse)
async def get_runtime_subscription(
    session: SessionData = Depends(require_authenticated_session),
    settings: Settings = Depends(get_settings),
    store: SessionStore = Depends(get_session_store),
    bridge: ColabBridge = Depends(get_colab_bridge),
) -> ColabSubscriptionResponse:
    token = await ensure_valid_access_token(
        session=session,
        settings=settings,
        store=store,
    )
    try:
        return await bridge.get_subscription(
            access_token=token,
            runtime_endpoint=session.runtime_endpoint,
        )
    except ColabRuntimeUnavailableError as exc:
        if exc.reason in ("UNAUTHENTICATED", "PERMISSION_DENIED"):
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.user_message,
            ) from exc
        logger.warning("Colab subscription lookup failed (non-auth): %s", exc)
        return ColabSubscriptionResponse(tier="UNKNOWN", label="Bilinmiyor")
    except (ColabBridgeError, ValueError) as exc:
        if isinstance(exc, ColabBridgeError):
            reason = _classify_mcp_error_reason(exc)
            if reason in ("UNAUTHENTICATED", "PERMISSION_DENIED"):
                err = bridge._build_unavailable_error(
                    reason=reason,
                    tried_specs=[],
                    raw_error=str(exc),
                )
                raise HTTPException(
                    status_code=err.status_code,
                    detail=err.user_message,
                ) from exc
        logger.warning("Colab subscription lookup failed (non-auth): %s", exc)
        return ColabSubscriptionResponse(tier="UNKNOWN", label="Bilinmiyor")


@router.get("/external", response_model=ExternalRuntimesResponse)
async def get_external_runtimes(
    session: SessionData = Depends(require_authenticated_session),
    settings: Settings = Depends(get_settings),
    store: SessionStore = Depends(get_session_store),
    bridge: ColabBridge = Depends(get_colab_bridge),
) -> ExternalRuntimesResponse:
    token = await ensure_valid_access_token(
        session=session,
        settings=settings,
        store=store,
    )
    try:
        return await bridge.list_active_runtimes(
            access_token=token,
            runtime_endpoint=session.runtime_endpoint,
            current_runtime_session_id=session.runtime_session_id,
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
    lock = _get_session_lifecycle_lock(store, session.session_id)
    async with lock:
        try:
            validate_notebook_id(payload.notebook_id)
            validated_acc = validate_accelerator(payload.accelerator)
            if payload.variant == "VARIANT_CPU" and validated_acc not in (None, "NONE"):
                raise ValueError("Cannot specify a GPU accelerator when variant is VARIANT_CPU.")
            effective_endpoint = payload.runtime_endpoint or session.runtime_endpoint
            if payload.runtime_endpoint is not None or session.runtime_endpoint is not None:
                bridge._validate_mcp_endpoint(effective_endpoint)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        token = await ensure_valid_access_token(
            session=session,
            settings=settings,
            store=store,
        )

        prior_runtime_sid = session.runtime_session_id
        prior_endpoint = session.runtime_endpoint
        prior_state = session.runtime_state

        try:
            listed = await bridge.list_active_runtimes(
                access_token=token,
                runtime_endpoint=effective_endpoint,
                current_runtime_session_id=prior_runtime_sid,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        except ColabBridgeError as exc:
            reason = _classify_mcp_error_reason(exc)
            if reason in ("UNAUTHENTICATED", "PERMISSION_DENIED"):
                err = bridge._build_unavailable_error(
                    reason=reason,
                    tried_specs=[],
                    raw_error=str(exc),
                )
                raise HTTPException(
                    status_code=err.status_code,
                    detail=err.user_message,
                ) from exc
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=str(exc),
            ) from exc

        external = [rt for rt in listed.runtimes if not rt.managed_by_app]
        if external and not payload.terminate_external_runtimes:
            if prior_runtime_sid:
                session.runtime_state = (
                    prior_state if prior_state in ("running", "warning_25m") else "running"
                )
            else:
                session.runtime_state = "disconnected"
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "EXTERNAL_RUNTIMES_ACTIVE",
                    "message": (
                        "Başka bir tarayıcıda veya oturumda açık Colab sistemi algılandı. "
                        "Devam ederseniz mevcut harici oturum delete_runtime ile kapatılacak."
                    ),
                    "external_runtimes": [rt.model_dump() for rt in external],
                },
            )

        session.runtime_state = "starting"
        session.notebook_id = payload.notebook_id
        session.runtime_message = (
            "Connecting to Google Colab CPU runtime..."
            if payload.variant == "VARIANT_CPU"
            else "Connecting to Google Colab GPU runtime..."
        )

        try:
            if prior_runtime_sid:
                await ws_manager.cancel_session_turn(session.session_id)
                ws_manager.cancel_session_approvals(session.session_id)
                try:
                    await bridge.stop_runtime(
                        access_token=token,
                        runtime_session_id=prior_runtime_sid,
                        runtime_endpoint=prior_endpoint,
                    )
                except Exception as exc:
                    logger.warning(
                        "Non-fatal error stopping prior runtime %s before replacement: %s",
                        prior_runtime_sid,
                        exc,
                    )
                session.runtime_session_id = None
                session.gpu = None
                session.system_ram_total_gb = None
                session.active_model_id = None
                session.llama_server_healthy = False
                session.last_remote_llama_health_ts = 0.0
                session.warning_active = False

            terminate_external = bool(external and payload.terminate_external_runtimes)
            if terminate_external:
                for ext_rt in external:
                    await bridge.delete_runtime_by_name(
                        access_token=token,
                        runtime_name=ext_rt.name,
                        runtime_endpoint=effective_endpoint,
                    )

            result = await bridge.start_runtime(
                access_token=token,
                notebook_id=payload.notebook_id,
                runtime_endpoint=payload.runtime_endpoint,
                accelerator=payload.accelerator,
                shape=payload.shape,
                variant=payload.variant,
                reuse_existing=not terminate_external,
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
        except Exception as exc:
            session.runtime_state = "error"
            session.runtime_message = str(exc)
            raise

        now = time.time()
        session.runtime_session_id = result.runtime_session_id
        session.runtime_endpoint = result.endpoint
        session.gpu = result.gpu
        session.system_ram_total_gb = result.system_ram_total_gb
        session.runtime_state = "running"
        session.warning_active = False
        session.last_activity_ts = now
        if result.gpu is not None:
            base_msg = f"Connected to {result.gpu.name} ({result.gpu.vram_total_gb:.2f} GB VRAM"
            if result.system_ram_total_gb is not None:
                base_msg += f" · {result.system_ram_total_gb:.1f} GB RAM"
            base_msg += ")"
        else:
            if result.system_ram_total_gb is not None:
                base_msg = f"Connected to Colab CPU runtime ({result.system_ram_total_gb:.1f} GB RAM)"
            else:
                base_msg = "Connected to Colab CPU runtime"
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

        healthy = await bridge.check_llama_server_health(
            session.llama_server_url or settings.llama_server_base_url
        )
        if not healthy and session.active_model_id and session.runtime_session_id:
            try:
                llama_port = urlparse(session.llama_server_url or settings.llama_server_base_url).port or 8080
                healthy = await bridge.check_remote_llama_health(
                    access_token=token,
                    runtime_session_id=session.runtime_session_id,
                    runtime_endpoint=session.runtime_endpoint,
                    port=llama_port,
                )
            except Exception as exc:
                logger.debug("Remote llama-server health fallback failed in start_runtime: %s", exc)
                healthy = False
            session.last_remote_llama_health_ts = time.time() if healthy else 0.0
        session.llama_server_healthy = healthy

        await ws_manager.broadcast_event(
            RuntimeMetricsEvent(
                gpu_name=result.gpu.name if result.gpu is not None else None,
                vram_total_gb=result.gpu.vram_total_gb if result.gpu is not None else 0.0,
                vram_used_gb=result.gpu.vram_used_gb if result.gpu is not None else 0.0,
                vram_free_gb=result.gpu.vram_free_gb if result.gpu is not None else 0.0,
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
    lock = _get_session_lifecycle_lock(store, session.session_id)
    async with lock:
        session.runtime_state = "stopping"
        try:
            await ws_manager.cancel_session_turn(session.session_id)
            ws_manager.cancel_session_approvals(session.session_id)
            runtime_sid = session.runtime_session_id
            if runtime_sid:
                try:
                    token = await ensure_valid_access_token(
                        session=session,
                        settings=settings,
                        store=store,
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to refresh OAuth token before stopping runtime %s; using stored token: %s",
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
                        "Non-fatal error stopping Colab runtime %s: %s",
                        runtime_sid,
                        exc,
                    )
        finally:
            session.runtime_session_id = None
            session.runtime_state = "disconnected"
            session.gpu = None
            session.system_ram_total_gb = None
            session.active_model_id = None
            session.llama_server_healthy = False
            session.last_remote_llama_health_ts = 0.0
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
    store: SessionStore = Depends(get_session_store),
    bridge: ColabBridge = Depends(get_colab_bridge),
) -> RuntimeStatusResponse:
    if session.runtime_session_id and session.runtime_state in ("running", "warning_25m"):
        healthy = await bridge.check_llama_server_health(
            session.llama_server_url or settings.llama_server_base_url
        )
        if not healthy and session.active_model_id:
            now = time.time()
            if (
                session.llama_server_healthy
                and session.last_remote_llama_health_ts > 0.0
                and (now - session.last_remote_llama_health_ts) < REMOTE_LLAMA_HEALTH_CACHE_SECONDS
            ):
                healthy = True
            else:
                try:
                    token = await ensure_valid_access_token(
                        session=session,
                        settings=settings,
                        store=store,
                    )
                    llama_port = urlparse(session.llama_server_url or settings.llama_server_base_url).port or 8080
                    healthy = await bridge.check_remote_llama_health(
                        access_token=token,
                        runtime_session_id=session.runtime_session_id,
                        runtime_endpoint=session.runtime_endpoint,
                        port=llama_port,
                    )
                except Exception as exc:
                    logger.debug("Remote llama-server health fallback failed in runtime_status: %s", exc)
                    healthy = False
                session.last_remote_llama_health_ts = time.time() if healthy else 0.0
        session.llama_server_healthy = healthy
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
        lock = _get_session_lifecycle_lock(store, sess.session_id)
        async with lock:
            if sess.runtime_state in ("running", "warning_25m", "starting"):
                sess.runtime_state = "auto_closed"
                sess.warning_active = False
                sess.llama_server_healthy = False
                sess.runtime_session_id = None
                sess.gpu = None
                sess.system_ram_total_gb = None
                sess.active_model_id = None
                sess.runtime_message = (
                    payload.reason or "Runtime automatically unassigned after 30 minutes of inactivity."
                )
            await ws_manager.cancel_session_turn(sess.session_id)
            ws_manager.cancel_session_approvals(sess.session_id)
        broadcasted += await ws_manager.broadcast_event(close_event, session_id=sess.session_id)
    return IdleSignalAck(ok=True, broadcasted_clients=broadcasted)
