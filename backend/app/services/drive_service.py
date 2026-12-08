from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Awaitable, Callable, Optional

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
MAX_NOTEBOOK_BYTES = 25 * 1024 * 1024  # 25 MiB
MAX_DRIVE_LIST_PAGES = 25

_FALLBACK_REFRESH_LOCKS: dict[str, asyncio.Lock] = {}


def _get_session_refresh_lock(store: SessionStore, session_id: str) -> asyncio.Lock:
    getter = getattr(store, "get_refresh_lock", None)
    if callable(getter):
        lock = getter(session_id)
        if isinstance(lock, asyncio.Lock):
            return lock
    return _FALLBACK_REFRESH_LOCKS.setdefault(session_id, asyncio.Lock())


def _parse_json_dict(resp: httpx.Response, *, context: str) -> dict[str, Any]:
    try:
        data = resp.json()
    except (ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Invalid JSON from {context}: {exc}",
        ) from exc
    if not isinstance(data, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Unexpected non-object JSON payload from {context}.",
        )
    return data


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
    try:
        async with managed_http_client(http_client, timeout=20.0) as client:
            resp = await client.post(
                refresh_url,
                json={"refresh_token": refresh_token},
            )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to contact Central Auth Proxy for token refresh: {exc}",
        ) from exc

    if resp.status_code != 200:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Google OAuth token expired and Central Auth Proxy refresh failed. Please sign in again.",
        )

    payload = _parse_json_dict(resp, context="Central Auth Proxy refresh")
    new_access_token = payload.get("access_token")
    if not isinstance(new_access_token, str) or not new_access_token:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Central Auth Proxy refresh response did not contain a valid access_token.",
        )

    raw_expires = payload.get("expires_in")
    expires_in = int(raw_expires) if isinstance(raw_expires, (int, float)) else None
    new_refresh = payload.get("refresh_token")
    store.update_tokens(
        session.session_id,
        access_token=new_access_token,
        refresh_token=new_refresh if isinstance(new_refresh, str) and new_refresh else None,
        expires_in=expires_in,
    )
    return new_access_token


async def ensure_valid_access_token(
    session: SessionData,
    settings: Settings,
    store: SessionStore,
    http_client: Optional[httpx.AsyncClient] = None,
    *,
    force_refresh: bool = False,
    failed_token: Optional[str] = None,
) -> str:
    """Return decrypted access token, transparently refreshing via Central Auth Proxy if expired."""
    now = time.time()
    current_token = session.get_access_token()
    if failed_token is not None and current_token and current_token != failed_token:
        return current_token
    if (
        not force_refresh
        and failed_token is None
        and (
            session.token_expires_at is None
            or session.token_expires_at > (now + 60)
            or not session.get_refresh_token()
        )
    ):
        return current_token

    lock = _get_session_refresh_lock(store, session.session_id)
    async with lock:
        now = time.time()
        current_token = session.get_access_token()
        if failed_token is not None and current_token and current_token != failed_token:
            return current_token
        if (
            not force_refresh
            and failed_token is None
            and (
                session.token_expires_at is None
                or session.token_expires_at > (now + 60)
                or not session.get_refresh_token()
            )
        ):
            return current_token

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

        cell_meta = cell.get("metadata")
        meta_id = cell_meta.get("id") if isinstance(cell_meta, dict) else None
        cell_id = str(cell.get("id") or meta_id or f"cell-{idx}")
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

    async def list_notebooks(
        self,
        access_token: str,
        *,
        on_unauthorized: Optional[Callable[[], Awaitable[str]]] = None,
    ) -> NotebookListResponse:
        current_token = access_token
        notebooks: list[NotebookSummary] = []
        page_token: Optional[str] = None
        refreshed = False

        async with managed_http_client(self._http_client, timeout=25.0) as client:
            for _ in range(MAX_DRIVE_LIST_PAGES):
                params: dict[str, Any] = {
                    "q": NOTEBOOK_LIST_QUERY,
                    "fields": NOTEBOOK_LIST_FIELDS,
                    "orderBy": "modifiedTime desc",
                    "pageSize": 100,
                }
                if page_token:
                    params["pageToken"] = page_token

                try:
                    resp = await client.get(
                        DRIVE_FILES_URL,
                        headers={"Authorization": f"Bearer {current_token}"},
                        params=params,
                    )
                except httpx.HTTPError as exc:
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail=f"Failed to contact Google Drive API: {exc}",
                    ) from exc

                if resp.status_code == 401 and on_unauthorized is not None and not refreshed:
                    refreshed = True
                    current_token = await on_unauthorized()
                    continue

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

                data = _parse_json_dict(resp, context="Google Drive API list")
                raw_files = data.get("files", [])
                if isinstance(raw_files, list):
                    for item in raw_files:
                        if isinstance(item, dict) and item.get("id"):
                            notebooks.append(
                                NotebookSummary(
                                    id=str(item["id"]),
                                    name=str(item.get("name", "Untitled.ipynb")),
                                    modified_time=str(item.get("modifiedTime", "")),
                                    mime_type=str(
                                        item.get("mimeType", "application/vnd.google.colaboratory")
                                    ),
                                )
                            )

                next_token = data.get("nextPageToken")
                if isinstance(next_token, str) and next_token.strip():
                    page_token = next_token.strip()
                else:
                    break

        return NotebookListResponse(notebooks=notebooks, total=len(notebooks))

    async def get_notebook_content(
        self,
        access_token: str,
        file_id: str,
        *,
        on_unauthorized: Optional[Callable[[], Awaitable[str]]] = None,
    ) -> NotebookContentResponse:
        safe_id = _validate_file_id(file_id)
        current_token = access_token
        meta_url = f"{DRIVE_FILES_URL}/{safe_id}"
        refreshed = False

        async with managed_http_client(self._http_client, timeout=30.0) as client:
            while True:
                headers = {"Authorization": f"Bearer {current_token}"}
                try:
                    meta_resp = await client.get(
                        meta_url,
                        headers=headers,
                        params={"fields": "id,name,modifiedTime,mimeType,size"},
                    )
                except httpx.HTTPError as exc:
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail=f"Failed to contact Google Drive metadata API: {exc}",
                    ) from exc

                if meta_resp.status_code == 401 and on_unauthorized is not None and not refreshed:
                    refreshed = True
                    current_token = await on_unauthorized()
                    continue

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

                metadata_payload = _parse_json_dict(meta_resp, context="Google Drive metadata")
                raw_size = metadata_payload.get("size")
                if raw_size is not None:
                    try:
                        file_size = int(raw_size)
                    except (ValueError, TypeError):
                        file_size = 0
                    if file_size > MAX_NOTEBOOK_BYTES:
                        raise HTTPException(
                            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                            detail=(
                                f"Notebook '{safe_id}' exceeds the 25 MB limit "
                                f"({file_size / (1024 * 1024):.1f} MB)."
                            ),
                        )

                media_bytes = b""
                should_retry_auth = False
                try:
                    async with client.stream(
                        "GET",
                        meta_url,
                        headers=headers,
                        params={"alt": "media"},
                    ) as media_resp:
                        if media_resp.status_code == 401 and on_unauthorized is not None and not refreshed:
                            refreshed = True
                            current_token = await on_unauthorized()
                            should_retry_auth = True
                        else:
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
                                err_bytes = await media_resp.aread()
                                raise HTTPException(
                                    status_code=status.HTTP_502_BAD_GATEWAY,
                                    detail=(
                                        f"Google Drive download error ({media_resp.status_code}): "
                                        f"{err_bytes.decode('utf-8', errors='replace')[:300]}"
                                    ),
                                )

                            raw_content_len = media_resp.headers.get("content-length")
                            if (
                                raw_content_len
                                and raw_content_len.isdigit()
                                and int(raw_content_len) > MAX_NOTEBOOK_BYTES
                            ):
                                raise HTTPException(
                                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                                    detail=(
                                        f"Notebook '{safe_id}' exceeds the 25 MB limit "
                                        f"({int(raw_content_len) / (1024 * 1024):.1f} MB)."
                                    ),
                                )

                            chunks: list[bytes] = []
                            total_bytes = 0
                            async for chunk in media_resp.aiter_bytes(chunk_size=65536):
                                total_bytes += len(chunk)
                                if total_bytes > MAX_NOTEBOOK_BYTES:
                                    raise HTTPException(
                                        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                                        detail=(
                                            f"Notebook '{safe_id}' exceeds the 25 MB limit "
                                            f"(>{MAX_NOTEBOOK_BYTES // (1024 * 1024)} MB)."
                                        ),
                                    )
                                chunks.append(chunk)
                            media_bytes = b"".join(chunks)
                except httpx.HTTPError as exc:
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail=f"Failed to download notebook from Google Drive: {exc}",
                    ) from exc

                if should_retry_auth:
                    continue
                break

        try:
            raw_notebook = json.loads(media_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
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
