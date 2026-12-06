from __future__ import annotations

from fastapi import APIRouter, Depends

from app.config import Settings, get_settings
from app.schemas.drive import NotebookContentResponse, NotebookListResponse
from app.services.drive_service import DriveService, ensure_valid_access_token
from app.services.session_store import (
    SessionData,
    SessionStore,
    get_session_store,
    require_authenticated_session,
)

router = APIRouter(prefix="/drive", tags=["drive"])


def get_drive_service() -> DriveService:
    return DriveService()


@router.get("/notebooks", response_model=NotebookListResponse)
async def list_drive_notebooks(
    session: SessionData = Depends(require_authenticated_session),
    settings: Settings = Depends(get_settings),
    store: SessionStore = Depends(get_session_store),
    drive_service: DriveService = Depends(get_drive_service),
) -> NotebookListResponse:
    token = await ensure_valid_access_token(
        session=session,
        settings=settings,
        store=store,
        http_client=drive_service._http_client,
    )
    return await drive_service.list_notebooks(token)


@router.get("/notebooks/{file_id}", response_model=NotebookContentResponse)
async def get_drive_notebook(
    file_id: str,
    session: SessionData = Depends(require_authenticated_session),
    settings: Settings = Depends(get_settings),
    store: SessionStore = Depends(get_session_store),
    drive_service: DriveService = Depends(get_drive_service),
) -> NotebookContentResponse:
    token = await ensure_valid_access_token(
        session=session,
        settings=settings,
        store=store,
        http_client=drive_service._http_client,
    )
    return await drive_service.get_notebook_content(token, file_id)
