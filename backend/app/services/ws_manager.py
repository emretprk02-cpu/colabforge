from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Coroutine, Optional

from fastapi import WebSocket
from pydantic import BaseModel

from app.schemas.ws import ToolApprovalResponseEvent

logger = logging.getLogger(__name__)


class ApprovalCancelledError(RuntimeError):
    """Raised when a pending tool-approval future is cancelled while its owning turn task is still active."""


class WebSocketManager:
    """Tracks active authenticated WebSocket connections and session/connection-scoped approval futures."""

    def __init__(self) -> None:
        self._connections: dict[str, set[WebSocket]] = {}
        self._pending_approvals: dict[
            tuple[str, str], asyncio.Future[ToolApprovalResponseEvent]
        ] = {}
        self._approval_connections: dict[tuple[str, str], Optional[str]] = {}
        self._active_turns: dict[str, asyncio.Task[None]] = {}
        self._lock = asyncio.Lock()

    async def connect(self, session_id: str, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock:
            self._connections.setdefault(session_id, set()).add(websocket)

    async def disconnect(self, session_id: str, websocket: WebSocket) -> None:
        async with self._lock:
            sockets = self._connections.get(session_id)
            if sockets is not None:
                sockets.discard(websocket)
                if not sockets:
                    self._connections.pop(session_id, None)

    async def send_event(self, websocket: WebSocket, event: BaseModel) -> None:
        await websocket.send_json(event.model_dump(mode="json"))

    async def broadcast_event(
        self,
        event: BaseModel,
        session_id: Optional[str] = None,
    ) -> int:
        payload = event.model_dump(mode="json")
        async with self._lock:
            if session_id is not None:
                targets = list(self._connections.get(session_id, set()))
            else:
                targets = [ws for sockets in self._connections.values() for ws in sockets]

        delivered = 0
        stale: list[WebSocket] = []
        for ws in targets:
            try:
                await ws.send_json(payload)
                delivered += 1
            except Exception as exc:
                logger.debug("Removing closed WebSocket during broadcast: %s", exc)
                stale.append(ws)

        if stale:
            async with self._lock:
                for sid, sockets in list(self._connections.items()):
                    for ws in stale:
                        sockets.discard(ws)
                    if not sockets:
                        self._connections.pop(sid, None)

        return delivered

    def create_approval_future(
        self,
        session_id: str,
        request_id: str,
        *,
        connection_id: Optional[str] = None,
    ) -> asyncio.Future[ToolApprovalResponseEvent]:
        loop = asyncio.get_running_loop()
        future: asyncio.Future[ToolApprovalResponseEvent] = loop.create_future()
        key = (session_id, request_id)
        self._pending_approvals[key] = future
        self._approval_connections[key] = connection_id
        return future

    def resolve_approval(
        self,
        session_id: str,
        response: ToolApprovalResponseEvent,
    ) -> bool:
        key = (session_id, response.request_id)
        future = self._pending_approvals.pop(key, None)
        self._approval_connections.pop(key, None)
        if future is None or future.done():
            return False
        future.set_result(response)
        return True

    def cancel_approval(self, session_id: str, request_id: str) -> None:
        key = (session_id, request_id)
        future = self._pending_approvals.pop(key, None)
        self._approval_connections.pop(key, None)
        if future is not None and not future.done():
            future.cancel()

    def cancel_connection_approvals(self, session_id: str, connection_id: str) -> int:
        """Cancel and remove pending tool-approval futures owned by `connection_id`."""
        cancelled = 0
        keys = [
            key
            for key in self._pending_approvals
            if key[0] == session_id and self._approval_connections.get(key) == connection_id
        ]
        for key in keys:
            future = self._pending_approvals.pop(key, None)
            self._approval_connections.pop(key, None)
            if future is not None and not future.done():
                future.cancel()
                cancelled += 1
        return cancelled

    def cancel_session_approvals(self, session_id: str) -> int:
        """Cancel and remove all pending tool-approval futures for `session_id`."""
        cancelled = 0
        keys = [key for key in self._pending_approvals if key[0] == session_id]
        for key in keys:
            future = self._pending_approvals.pop(key, None)
            self._approval_connections.pop(key, None)
            if future is not None and not future.done():
                future.cancel()
                cancelled += 1
        return cancelled

    async def cancel_session_turn(self, session_id: str) -> bool:
        """Cancel and remove the active agent turn task for `session_id`, if any."""
        async with self._lock:
            turn_task = self._active_turns.pop(session_id, None)
        if turn_task is not None and not turn_task.done():
            turn_task.cancel()
            return True
        return False

    async def close_session_connections(
        self,
        session_id: str,
        *,
        code: int = 4401,
        reason: str = "Session ended",
    ) -> int:
        """Cancel pending approvals and close all active WebSockets for `session_id`."""
        self.cancel_session_approvals(session_id)
        async with self._lock:
            sockets = list(self._connections.pop(session_id, set()))
            turn_task = self._active_turns.pop(session_id, None)

        if turn_task is not None and not turn_task.done():
            turn_task.cancel()

        closed = 0
        for ws in sockets:
            try:
                await ws.close(code=code, reason=reason)
                closed += 1
            except Exception as exc:
                logger.debug("Ignoring error closing WebSocket for session %s: %s", session_id, exc)
        return closed

    async def start_session_turn(
        self,
        session_id: str,
        coro_factory: Callable[[], Coroutine[Any, Any, None]],
    ) -> Optional[asyncio.Task[None]]:
        """Start and register an active agent turn task for `session_id` if none is running."""
        async with self._lock:
            existing = self._active_turns.get(session_id)
            if existing is not None and not existing.done():
                return None
            task = asyncio.create_task(coro_factory())
            self._active_turns[session_id] = task
            task.add_done_callback(lambda t: self.clear_turn(session_id, t))
            return task

    def clear_turn(self, session_id: str, task: asyncio.Task[None]) -> None:
        """Remove the registered turn task for `session_id` if it matches `task`."""
        if self._active_turns.get(session_id) is task:
            self._active_turns.pop(session_id, None)

    def active_connection_count(self) -> int:
        return sum(len(sockets) for sockets in self._connections.values())


_default_ws_manager = WebSocketManager()


def get_ws_manager() -> WebSocketManager:
    return _default_ws_manager
