from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import Settings, get_settings
from app.routers import auth, drive, models, runtime, ws
from app.services.http_client import close_http_client, init_http_client


@asynccontextmanager
async def lifespan(_application: FastAPI) -> AsyncIterator[None]:
    init_http_client()
    try:
        yield
    finally:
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
