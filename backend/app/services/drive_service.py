from __future__ import annotations

import json
import re
import time
from typing import Any, Optional

import httpx
from fastapi import HTTPException, status

from app.config import Settings
from app.schemas.drive import (
    NotebookCell,
    NotebookContentResponse,
    NotebookListResponse,
    NotebookSummary,
)
from app.services.http_client import managed_http_client
from app.services.session_store import SessionData, SessionStore

DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
NOTEBOOK_LIST_QUERY = (
    "(mimeType = 'application/vnd.google.colaboratory' or name contains '.ipynb') "
    "and trashed = false"
)
NOTEBOOK_LIST_FIELDS = "files(id, name, modifiedTime, mimeType)"
_DRIVE_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")


async def _refresh_access_token(
    session: SessionData,
    settings: Settings,
    store: SessionStore,
    http_client: Optional[httpx.AsyncClient] = None,
) -> str:
    """Refresh an expired Google access token exclusively via Central Auth Proxy."""
    refresh_token = session.get_refresh_token()
    if not refresh_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Google OAuth token expired and no refresh token is available. Please sign in again.",
        )

    refresh_url = f"{settings.auth_proxy_url.rstrip('/')}/auth/refresh"
    async with managed_http_client(http_client, timeout=20.0) as client:
        resp = await client.post(
            refresh_url,
            json={"refresh_token": refresh_token},
        )
    if resp.status_code != 200:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Google OAuth token expired and Central Auth Proxy refresh failed. Please sign in again.",
        )

    payload = resp.json()
    new_access_token = payload.get("access_token")
    if not new_access_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Central Auth Proxy refresh response did not contain an access_token.",
        )

    raw_expires = payload.get("expires_in")
    expires_in = int(raw_expires) if isinstance(raw_expires, (int, float)) else None
    store.update_tokens(
        session.session_id,
        access_token=new_access_token,
        refresh_token=payload.get("refresh_token"),
        expires_in=expires_in,
    )
    return new_access_token


async def ensure_valid_access_token(
    session: SessionData,
    settings: Settings,
    store: SessionStore,
    http_client: Optional[httpx.AsyncClient] = None,
) -> str:
    """Return decrypted access token, transparently refreshing via Central Auth Proxy if expired."""
    now = time.time()
    if (
        session.token_expires_at is None
        or session.token_expires_at > (now + 60)
        or not session.get_refresh_token()
    ):
        return session.get_access_token()

    return await _refresh_access_token(
        session=session,
        settings=settings,
        store=store,
        http_client=http_client,
    )


def _validate_file_id(file_id: str) -> str:
    cleaned = file_id.strip()
    if not _DRIVE_FILE_ID_RE.match(cleaned):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid Google Drive file_id format.",
        )
    return cleaned


def _parse_ipynb_cells(raw_notebook: dict[str, Any]) -> list[NotebookCell]:
    cells: list[NotebookCell] = []
    raw_cells = raw_notebook.get("cells")
    if not isinstance(raw_cells, list):
        return cells

    for idx, cell in enumerate(raw_cells):
        if not isinstance(cell, dict):
            continue
        cell_type = cell.get("cell_type", "code")
        if cell_type not in ("code", "markdown", "raw"):
            cell_type = "raw"

        raw_source = cell.get("source", "")
        if isinstance(raw_source, list):
            source_text = "".join(str(line) for line in raw_source)
        else:
            source_text = str(raw_source)

        cell_id = str(cell.get("id") or cell.get("metadata", {}).get("id") or f"cell-{idx}")
        exec_count = cell.get("execution_count")
        if not isinstance(exec_count, int):
            exec_count = None

        raw_outputs = cell.get("outputs")
        outputs = (
            [out for out in raw_outputs if isinstance(out, dict)]
            if isinstance(raw_outputs, list)
            else []
        )

        cells.append(
            NotebookCell(
                id=cell_id,
                cell_type=cell_type,
                source=source_text,
                execution_count=exec_count,
                outputs=outputs,
            )
        )
    return cells


class DriveService:
    """Real Google Drive API v3 client for listing and reading .ipynb / Colab notebooks."""

    def __init__(self, http_client: Optional[httpx.AsyncClient] = None) -> None:
        self._http_client = http_client

    async def list_notebooks(self, access_token: str) -> NotebookListResponse:
        headers = {"Authorization": f"Bearer {access_token}"}
        params = {
            "q": NOTEBOOK_LIST_QUERY,
            "fields": NOTEBOOK_LIST_FIELDS,
            "orderBy": "modifiedTime desc",
            "pageSize": 100,
        }
        async with managed_http_client(self._http_client, timeout=25.0) as client:
            resp = await client.get(DRIVE_FILES_URL, headers=headers, params=params)

        if resp.status_code == 401:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Google Drive API rejected the access token. Please sign in again.",
            )
        if resp.status_code >= 400:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Google Drive API error ({resp.status_code}): {resp.text[:300]}",
            )

        data = resp.json()
        raw_files = data.get("files", [])
        notebooks = [
            NotebookSummary(
                id=str(item["id"]),
                name=str(item.get("name", "Untitled.ipynb")),
                modified_time=str(item.get("modifiedTime", "")),
                mime_type=str(item.get("mimeType", "application/vnd.google.colaboratory")),
            )
            for item in raw_files
            if isinstance(item, dict) and item.get("id")
        ]
        return NotebookListResponse(notebooks=notebooks, total=len(notebooks))

    async def get_notebook_content(
        self,
        access_token: str,
        file_id: str,
    ) -> NotebookContentResponse:
        safe_id = _validate_file_id(file_id)
        headers = {"Authorization": f"Bearer {access_token}"}
        meta_url = f"{DRIVE_FILES_URL}/{safe_id}"

        async with managed_http_client(self._http_client, timeout=30.0) as client:
            meta_resp = await client.get(
                meta_url,
                headers=headers,
                params={"fields": "id,name,modifiedTime,mimeType"},
            )
            if meta_resp.status_code == 401:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Google Drive API rejected the access token.",
                )
            if meta_resp.status_code == 404:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Notebook '{safe_id}' was not found in Google Drive.",
                )
            if meta_resp.status_code >= 400:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=f"Google Drive metadata error ({meta_resp.status_code}): {meta_resp.text[:300]}",
                )
            metadata_payload = meta_resp.json()

            media_resp = await client.get(
                meta_url,
                headers=headers,
                params={"alt": "media"},
            )
            if media_resp.status_code == 401:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Google Drive API rejected the access token while downloading notebook.",
                )
            if media_resp.status_code == 404:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Notebook content for '{safe_id}' was not found.",
                )
            if media_resp.status_code >= 400:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=f"Google Drive download error ({media_resp.status_code}): {media_resp.text[:300]}",
                )

        try:
            raw_notebook = media_resp.json()
        except json.JSONDecodeError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"File '{safe_id}' is not valid .ipynb JSON: {exc}",
            ) from exc

        if not isinstance(raw_notebook, dict):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Notebook '{safe_id}' root JSON must be an object.",
            )

        cells = _parse_ipynb_cells(raw_notebook)
        nb_metadata = raw_notebook.get("metadata")
        if not isinstance(nb_metadata, dict):
            nb_metadata = {}

        return NotebookContentResponse(
            id=str(metadata_payload.get("id", safe_id)),
            name=str(metadata_payload.get("name", f"{safe_id}.ipynb")),
            modified_time=str(metadata_payload.get("modifiedTime", "")),
            cells=cells,
            metadata=nb_metadata,
            raw_json=raw_notebook,
        )
