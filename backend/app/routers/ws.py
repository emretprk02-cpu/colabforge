from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, TypeAdapter, ValidationError

from app.config import Settings, get_settings
from app.schemas.ws import (
    ClientHeartbeatEvent,
    ClientWsMessage,
    RuntimeMetricsEvent,
    ToolApprovalRequestEvent,
    ToolApprovalResponseEvent,
    UserPromptEvent,
    WsErrorEvent,
)
from app.services.agent_engine import AgentEngine
from app.services.colab_bridge import ColabBridge, get_colab_bridge
from app.services.drive_service import ensure_valid_access_token
from app.services.session_store import (
    SessionStore,
    extract_session_id_from_websocket,
    get_session_store,
)
from app.services.ws_manager import ApprovalCancelledError, WebSocketManager, get_ws_manager

logger = logging.getLogger(__name__)

router = APIRouter(tags=["ws"])

_client_message_adapter: TypeAdapter[ClientWsMessage] = TypeAdapter(ClientWsMessage)


def get_agent_engine(
    settings: Settings = Depends(get_settings),
    bridge: ColabBridge = Depends(get_colab_bridge),
    store: SessionStore = Depends(get_session_store),
) -> AgentEngine:
    return AgentEngine(settings=settings, colab_bridge=bridge, store=store)


@router.websocket("/ws/agent")
async def agent_websocket(
    websocket: WebSocket,
    settings: Settings = Depends(get_settings),
    store: SessionStore = Depends(get_session_store),
    ws_manager: WebSocketManager = Depends(get_ws_manager),
    bridge: ColabBridge = Depends(get_colab_bridge),
    engine: AgentEngine = Depends(get_agent_engine),
) -> None:
    origin = websocket.headers.get("origin")
    if origin is not None:
        normalized_origin = origin.strip().rstrip("/")
        allowed = {o.strip().rstrip("/") for o in settings.cors_origins}
        if normalized_origin not in allowed:
            await websocket.close(code=4403, reason="Forbidden WebSocket Origin")
            return

    try:
        session_id = extract_session_id_from_websocket(websocket, settings)
    except ValueError as exc:
        await websocket.close(code=4400, reason=str(exc))
        return

    session = store.get_session(session_id)
    if session is None:
        await websocket.close(code=4401, reason="Unauthorized: valid HttpOnly session cookie required")
        return

    await ws_manager.connect(session.session_id, websocket)
    connection_id = uuid.uuid4().hex
    active_tasks: set[asyncio.Task[None]] = set()

    async def emit(event: BaseModel) -> None:
        await ws_manager.send_event(websocket, event)

    async def request_approval(
        approval_request: ToolApprovalRequestEvent,
    ) -> ToolApprovalResponseEvent:
        future = ws_manager.create_approval_future(
            session.session_id,
            approval_request.request_id,
            connection_id=connection_id,
        )
        try:
            await emit(approval_request)
            return await asyncio.wait_for(future, timeout=300.0)
        except asyncio.TimeoutError:
            return ToolApprovalResponseEvent(
                request_id=approval_request.request_id,
                approved=False,
                reason="Tool approval request timed out after 300 seconds.",
            )
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if future.cancelled() and (task is None or task.cancelling() == 0):
                raise ApprovalCancelledError(
                    "Tool approval request was cancelled (runtime stopped or session state changed)."
                ) from None
            raise
        finally:
            ws_manager.cancel_approval(session.session_id, approval_request.request_id)

    try:
        while True:
            try:
                raw_payload = await websocket.receive_json()
            except WebSocketDisconnect:
                raise
            except (json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
                current_session = store.get_session(session.session_id)
                if current_session is None:
                    await websocket.close(code=4401, reason="Session expired or revoked")
                    return
                await emit(
                    WsErrorEvent(
                        code="invalid_ws_payload",
                        message=f"Malformed WebSocket JSON frame: {exc}",
                        recoverable=True,
                    )
                )
                continue

            current_session = store.get_session(session.session_id)
            if current_session is None:
                await websocket.close(code=4401, reason="Session expired or revoked")
                return
            session = current_session
            store.touch_session(session.session_id)

            try:
                message = _client_message_adapter.validate_python(raw_payload)
            except ValidationError as exc:
                await emit(
                    WsErrorEvent(
                        code="invalid_ws_message",
                        message=f"Invalid WebSocket message schema: {exc.errors()}",
                        recoverable=True,
                    )
                )
                continue

            if isinstance(message, ToolApprovalResponseEvent):
                resolved = ws_manager.resolve_approval(session.session_id, message)
                if not resolved:
                    await emit(
                        WsErrorEvent(
                            code="unknown_approval_request",
                            message=f"No pending approval request found for '{message.request_id}'.",
                            recoverable=True,
                        )
                    )
                continue

            if isinstance(message, ClientHeartbeatEvent):
                now = time.time()
                session.last_activity_ts = now
                session.warning_active = False
                if session.runtime_state == "warning_25m":
                    session.runtime_state = "running"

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
                        logger.warning(
                            "Failed to update /tmp/agent_last_activity.ts via WS heartbeat: %s",
                            exc,
                        )

                gpu = session.gpu
                await emit(
                    RuntimeMetricsEvent(
                        gpu_name=gpu.name if gpu else None,
                        vram_total_gb=gpu.vram_total_gb if gpu else 0.0,
                        vram_used_gb=gpu.vram_used_gb if gpu else 0.0,
                        vram_free_gb=gpu.vram_free_gb if gpu else 0.0,
                        idle_seconds=0,
                        remaining_seconds=settings.watchdog_shutdown_seconds,
                    )
                )
                continue

            if isinstance(message, UserPromptEvent):
                started_task = await ws_manager.start_session_turn(
                    session.session_id,
                    lambda msg=message, sess=session: engine.run_prompt(
                        session=sess,
                        prompt_event=msg,
                        emit=emit,
                        request_approval=request_approval,
                    ),
                )
                if started_task is None:
                    await emit(
                        WsErrorEvent(
                            code="agent_turn_in_progress",
                            message=(
                                "An agent turn is already running for this session. "
                                "Please wait for it to finish before sending another prompt."
                            ),
                            recoverable=True,
                        )
                    )
                    continue
                active_tasks.add(started_task)
                started_task.add_done_callback(active_tasks.discard)

    except WebSocketDisconnect:
        logger.debug("WebSocket disconnected for session %s", session.session_id)
    finally:
        for task in list(active_tasks):
            if not task.done():
                task.cancel()
        if active_tasks:
            await asyncio.gather(*list(active_tasks), return_exceptions=True)
        ws_manager.cancel_connection_approvals(session.session_id, connection_id)
        await ws_manager.disconnect(session.session_id, websocket)
