from __future__ import annotations

import asyncio
import logging
from typing import Optional

from fastapi import WebSocket
from pydantic import BaseModel

from app.schemas.ws import ToolApprovalResponseEvent

logger = logging.getLogger(__name__)


class WebSocketManager:
    """Tracks active authenticated WebSocket connections and session-scoped approval futures."""

    def __init__(self) -> None:
        self._connections: dict[str, set[WebSocket]] = {}
        self._pending_approvals: dict[
            tuple[str, str], asyncio.Future[ToolApprovalResponseEvent]
        ] = {}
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
    ) -> asyncio.Future[ToolApprovalResponseEvent]:
        loop = asyncio.get_running_loop()
        future: asyncio.Future[ToolApprovalResponseEvent] = loop.create_future()
        self._pending_approvals[(session_id, request_id)] = future
        return future

    def resolve_approval(
        self,
        session_id: str,
        response: ToolApprovalResponseEvent,
    ) -> bool:
        key = (session_id, response.request_id)
        future = self._pending_approvals.pop(key, None)
        if future is None or future.done():
            return False
        future.set_result(response)
        return True

    def cancel_approval(self, session_id: str, request_id: str) -> None:
        future = self._pending_approvals.pop((session_id, request_id), None)
        if future is not None and not future.done():
            future.cancel()

    def active_connection_count(self) -> int:
        return sum(len(sockets) for sockets in self._connections.values())


_default_ws_manager = WebSocketManager()


def get_ws_manager() -> WebSocketManager:
    return _default_ws_manager
