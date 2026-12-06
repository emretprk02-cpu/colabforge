from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional

import httpx

_shared_http_client: Optional[httpx.AsyncClient] = None


def create_async_http_client(timeout: float = 30.0) -> httpx.AsyncClient:
    """Create a real httpx.AsyncClient for Auth Proxy, Drive API v3, Colab MCP, and llama-server."""
    return httpx.AsyncClient(
        timeout=httpx.Timeout(timeout),
        follow_redirects=False,
        headers={"User-Agent": "ColabAgentIDE/2.0"},
    )


def init_http_client(timeout: float = 30.0) -> httpx.AsyncClient:
    """Initialize (or return) the process-wide shared httpx.AsyncClient for FastAPI lifespan."""
    global _shared_http_client
    if _shared_http_client is None or _shared_http_client.is_closed:
        _shared_http_client = create_async_http_client(timeout=timeout)
    return _shared_http_client


def get_shared_http_client() -> Optional[httpx.AsyncClient]:
    """Return the active shared httpx.AsyncClient if initialized and open."""
    if _shared_http_client is not None and not _shared_http_client.is_closed:
        return _shared_http_client
    return None


async def close_http_client() -> None:
    """Cleanly close the shared httpx.AsyncClient on FastAPI application shutdown."""
    global _shared_http_client
    client = _shared_http_client
    _shared_http_client = None
    if client is not None and not client.is_closed:
        await client.aclose()


@asynccontextmanager
async def managed_http_client(
    client: Optional[httpx.AsyncClient] = None,
    timeout: float = 30.0,
) -> AsyncIterator[httpx.AsyncClient]:
    if client is not None:
        yield client
        return
    shared = get_shared_http_client()
    if shared is not None and timeout <= 30.0:
        yield shared
        return
    async with create_async_http_client(timeout=timeout) as owned:
        yield owned
