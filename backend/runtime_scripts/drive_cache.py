#!/usr/bin/env python3
"""
Google Drive persistent model cache for Colab Agent IDE (v2.0).

Stores and restores GGUF model files between Google Drive ('Colab Agent IDE Models'
folder, using the app-scoped `drive.file` OAuth scope) and Colab's local NVMe
directory (`/content/models`).

Models are ALWAYS executed by llama-server from local NVMe (`/content/models`);
Google Drive acts strictly as an optional persistent cache so subsequent sessions
avoid re-downloading multi-GB weights from Hugging Face.

Security:
  - OAuth access tokens are NEVER accepted via CLI arguments (prevents `ps aux` leaks).
    They are read exclusively from the environment variable named by `--token-env`
    (default: `GOOGLE_DRIVE_ACCESS_TOKEN`).
  - Destination directory is validated to stay on local NVMe (never under `/content/drive`).
  - Zero threading, zero mocks, stdlib-only HTTP.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

DEFAULT_DEST_DIR = "/content/models"
DEFAULT_FOLDER_NAME = "Colab Agent IDE Models"
DEFAULT_TOKEN_ENV = "GOOGLE_DRIVE_ACCESS_TOKEN"

DRIVE_API_BASE = os.environ.get("DRIVE_API_BASE", "https://www.googleapis.com/drive/v3").rstrip("/")
DRIVE_UPLOAD_BASE = os.environ.get(
    "DRIVE_UPLOAD_BASE", "https://www.googleapis.com/upload/drive/v3"
).rstrip("/")
DRIVE_FOLDER_MIME = "application/vnd.google-apps.folder"
TRUSTED_DRIVE_ORIGINS: tuple[tuple[str, str], ...] = (("https", "www.googleapis.com"),)

DOWNLOAD_CHUNK_BYTES = 8 * 1024 * 1024  # 8 MiB
UPLOAD_CHUNK_BYTES = 32 * 1024 * 1024  # 32 MiB (multiple of 256 KiB per Drive resumable spec)
MIN_FREE_DISK_BUFFER_BYTES = 512 * 1024 * 1024  # 512 MiB
MAX_RETRIES = 6

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_MISSING_TOKEN = 2
EXIT_QUOTA_EXCEEDED = 3
EXIT_UNAUTHORIZED = 4

_GGUF_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.gguf$")


class DriveCacheError(RuntimeError):
    """Structured error raised by Drive cache operations."""

    def __init__(self, message: str, *, code: str = "drive_error", exit_code: int = EXIT_ERROR) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


@dataclass(frozen=True)
class DriveFileEntry:
    id: str
    name: str
    size: Optional[int] = None


def validate_gguf_filename(filename: str) -> str:
    """Validate that the target model filename is a plain GGUF basename without path traversal."""
    cleaned = filename.strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise DriveCacheError(f"Invalid GGUF filename: {filename!r}", code="invalid_filename")
    if not _GGUF_FILENAME_RE.match(cleaned):
        raise DriveCacheError(
            f"Filename must match '^[A-Za-z0-9._-]+\\.gguf$': {filename!r}",
            code="invalid_filename",
        )
    return cleaned


def validate_local_nvme_dest(dest_dir: str) -> Path:
    """Ensure the model cache directory is on local NVMe and never inside /content/drive."""
    raw = dest_dir.strip()
    if not raw or "\x00" in raw:
        raise DriveCacheError("Destination directory cannot be empty.", code="invalid_dest")
    normalized_posix = posixpath.normpath(raw.replace("\\", "/"))
    if normalized_posix == "/content/drive" or normalized_posix.startswith("/content/drive/"):
        raise DriveCacheError(
            "Destination directory must be on local Colab NVMe (/content/models), never under /content/drive.",
            code="invalid_dest",
        )
    resolved = Path(raw).expanduser().resolve()
    resolved_posix = posixpath.normpath(str(resolved).replace("\\", "/"))
    if resolved_posix == "/content/drive" or resolved_posix.startswith("/content/drive/"):
        raise DriveCacheError(
            "Resolved destination points into /content/drive; local NVMe path required.",
            code="invalid_dest",
        )
    return resolved


def resolve_drive_token(token_env: str = DEFAULT_TOKEN_ENV) -> str:
    """Read the Google Drive OAuth access token strictly from an environment variable."""
    env_name = token_env.strip() or DEFAULT_TOKEN_ENV
    token = os.environ.get(env_name, "").strip()
    if not token:
        raise DriveCacheError(
            f"Google Drive access token missing in environment variable '{env_name}'.",
            code="missing_token",
            exit_code=EXIT_MISSING_TOKEN,
        )
    return token


def _escape_drive_query_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _classify_http_error(exc: urllib.error.HTTPError) -> DriveCacheError:
    body_text = ""
    try:
        body_text = exc.read().decode("utf-8", errors="replace")
    except Exception:
        body_text = str(exc)

    lowered = body_text.lower()
    if exc.code == 401:
        return DriveCacheError(
            "Google Drive access token was rejected (HTTP 401). Please sign in again.",
            code="unauthorized",
            exit_code=EXIT_UNAUTHORIZED,
        )
    if exc.code == 403 and ("storagequotaexceeded" in lowered or "quota" in lowered):
        return DriveCacheError(
            "Google Drive depolama kotası dolu (storageQuotaExceeded). Model NVMe üzerinde çalışmaya devam edecek.",
            code="drive_quota_exceeded",
            exit_code=EXIT_QUOTA_EXCEEDED,
        )
    return DriveCacheError(
        f"Google Drive API HTTP {exc.code}: {body_text[:400]}",
        code=f"http_{exc.code}",
        exit_code=EXIT_ERROR,
    )


def _parse_and_validate_port(parsed: urllib.parse.SplitResult) -> Optional[int]:
    try:
        return parsed.port
    except ValueError:
        return -1


def is_trusted_drive_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.username is not None or parsed.password is not None:
        return False
    port = _parse_and_validate_port(parsed)
    if port == -1:
        return False
    scheme = parsed.scheme.lower()
    if scheme == "https" and port not in (None, 443):
        return False
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        return False
    return (scheme, hostname) in TRUSTED_DRIVE_ORIGINS


def is_trusted_drive_download_redirect_url(url: str) -> bool:
    """Allow HTTPS *.googleusercontent.com CDN targets for GET media download redirects."""
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.username is not None or parsed.password is not None:
        return False
    port = _parse_and_validate_port(parsed)
    if port not in (None, 443):
        return False
    if parsed.scheme.lower() != "https":
        return False
    hostname = (parsed.hostname or "").lower().rstrip(".")
    return hostname.endswith(".googleusercontent.com") and len(hostname) > len(".googleusercontent.com")


def validate_drive_url(url: str, *, label: str = "Drive API URL") -> str:
    cleaned = url.strip()
    if not cleaned or not is_trusted_drive_url(cleaned):
        raise DriveCacheError(
            f"Untrusted {label} '{url}'. Only allowed Google Drive origins are permitted.",
            code="untrusted_url",
        )
    return cleaned


class _DriveAuthStrippingRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strip Authorization and validate redirect origins on Google Drive requests."""

    def __init__(self, *, allow_media_redirects: bool = True) -> None:
        super().__init__()
        self._allow_media_redirects = allow_media_redirects

    def http_error_308(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
    ) -> Any:
        # Google Drive resumable upload PUT/Content-Range requests return HTTP 308 (Resume Incomplete);
        # return None so urllib raises HTTPError(308) directly to the upload state machine.
        method = req.get_method().upper() if hasattr(req, "get_method") else ""
        has_content_range = req.has_header("Content-Range") if hasattr(req, "has_header") else False
        if method == "PUT" or has_content_range:
            return None
        return self.http_error_307(req, fp, code, msg, headers)

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> Optional[urllib.request.Request]:
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None:
            return None
        if is_trusted_drive_url(redirected.full_url):
            return redirected

        for header_name in list(redirected.headers.keys()):
            if header_name.lower() == "authorization":
                del redirected.headers[header_name]
        for header_name in list(redirected.unredirected_hdrs.keys()):
            if header_name.lower() == "authorization":
                del redirected.unredirected_hdrs[header_name]

        method = req.get_method().upper() if hasattr(req, "get_method") else ""
        if (
            self._allow_media_redirects
            and method == "GET"
            and is_trusted_drive_download_redirect_url(redirected.full_url)
        ):
            return redirected

        raise urllib.error.URLError(
            f"Blocked redirect from Google Drive API to untrusted URL: {redirected.full_url}"
        )


def _build_drive_opener(*, allow_media_redirects: bool = False) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        _DriveAuthStrippingRedirectHandler(allow_media_redirects=allow_media_redirects)
    )


def _drive_json_request(
    *,
    method: str,
    url: str,
    token: str,
    payload: Optional[dict[str, Any]] = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    validated_url = validate_drive_url(url, label="Drive API URL")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    data: Optional[bytes] = None
    if payload is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
        data = json.dumps(payload).encode("utf-8")

    opener = _build_drive_opener()
    req = urllib.request.Request(validated_url, data=data, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        raise _classify_http_error(exc) from exc
    except urllib.error.URLError as exc:
        raise DriveCacheError(f"Network error contacting Google Drive API: {exc}") from exc


def find_cache_folder(
    *,
    token: str,
    folder_name: str = DEFAULT_FOLDER_NAME,
    api_base: Optional[str] = None,
) -> Optional[str]:
    """Read-only lookup of the app-scoped model cache folder on Google Drive."""
    base = validate_drive_url((api_base or DRIVE_API_BASE).rstrip("/"), label="DRIVE_API_BASE")
    escaped_name = _escape_drive_query_literal(folder_name)
    query = (
        f"name = '{escaped_name}' and mimeType = '{DRIVE_FOLDER_MIME}' and trashed = false"
    )
    params = urllib.parse.urlencode({"q": query, "fields": "files(id,name)", "pageSize": 5})
    data = _drive_json_request(method="GET", url=f"{base}/files?{params}", token=token)
    files = data.get("files") or []
    if isinstance(files, list) and files and isinstance(files[0], dict) and files[0].get("id"):
        return str(files[0]["id"])
    return None


def create_cache_folder(
    *,
    token: str,
    folder_name: str = DEFAULT_FOLDER_NAME,
    api_base: Optional[str] = None,
) -> str:
    """Create the app-scoped model cache folder on Google Drive."""
    base = validate_drive_url((api_base or DRIVE_API_BASE).rstrip("/"), label="DRIVE_API_BASE")
    created = _drive_json_request(
        method="POST",
        url=f"{base}/files?fields=id,name",
        token=token,
        payload={"name": folder_name, "mimeType": DRIVE_FOLDER_MIME},
    )
    folder_id = created.get("id")
    if not folder_id:
        raise DriveCacheError("Google Drive folder creation did not return an id.")
    return str(folder_id)


def find_or_create_cache_folder(
    *,
    token: str,
    folder_name: str = DEFAULT_FOLDER_NAME,
    api_base: Optional[str] = None,
) -> str:
    """Locate the app-scoped model cache folder on Google Drive or create it if absent."""
    existing = find_cache_folder(token=token, folder_name=folder_name, api_base=api_base)
    if existing is not None:
        return existing
    return create_cache_folder(token=token, folder_name=folder_name, api_base=api_base)


def find_cached_file(
    *,
    token: str,
    folder_id: str,
    filename: str,
    api_base: Optional[str] = None,
) -> Optional[DriveFileEntry]:
    """Find the newest cached GGUF file matching `filename` inside `folder_id`."""
    base = validate_drive_url((api_base or DRIVE_API_BASE).rstrip("/"), label="DRIVE_API_BASE")
    escaped_name = _escape_drive_query_literal(filename)
    escaped_folder = _escape_drive_query_literal(folder_id)
    query = (
        f"name = '{escaped_name}' and '{escaped_folder}' in parents and trashed = false"
    )
    params = urllib.parse.urlencode(
        {"q": query, "fields": "files(id,name,size)", "orderBy": "modifiedTime desc", "pageSize": 5}
    )
    data = _drive_json_request(method="GET", url=f"{base}/files?{params}", token=token)
    files = data.get("files") or []
    if not isinstance(files, list) or not files:
        return None
    entry = files[0]
    if not isinstance(entry, dict) or not entry.get("id"):
        return None
    raw_size = entry.get("size")
    size_int = int(raw_size) if raw_size is not None and str(raw_size).isdigit() else None
    return DriveFileEntry(
        id=str(entry["id"]),
        name=str(entry.get("name", filename)),
        size=size_int,
    )


def _check_free_disk_space(dest_dir: Path, required_bytes: int) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(dest_dir)
    needed = required_bytes + MIN_FREE_DISK_BUFFER_BYTES
    if usage.free < needed:
        raise DriveCacheError(
            f"Insufficient free NVMe space at {dest_dir}: need {needed / (1024**3):.2f} GB, "
            f"available {usage.free / (1024**3):.2f} GB.",
            code="insufficient_disk_space",
        )


def restore_model_from_drive(
    *,
    token: str,
    filename: str,
    dest_dir: str = DEFAULT_DEST_DIR,
    folder_name: str = DEFAULT_FOLDER_NAME,
    api_base: Optional[str] = None,
    chunk_bytes: int = DOWNLOAD_CHUNK_BYTES,
) -> dict[str, Any]:
    """Restore a cached GGUF file from Google Drive to local Colab NVMe with Range resume."""
    safe_name = validate_gguf_filename(filename)
    dest_path = validate_local_nvme_dest(dest_dir)
    dest_path.mkdir(parents=True, exist_ok=True)
    base = validate_drive_url((api_base or DRIVE_API_BASE).rstrip("/"), label="DRIVE_API_BASE")

    folder_id = find_cache_folder(token=token, folder_name=folder_name, api_base=base)
    if folder_id is None:
        return {
            "found": False,
            "folder_id": None,
            "filename": safe_name,
        }
    entry = find_cached_file(token=token, folder_id=folder_id, filename=safe_name, api_base=base)
    if entry is None:
        return {
            "found": False,
            "folder_id": folder_id,
            "filename": safe_name,
        }

    final_path = dest_path / safe_name
    if final_path.is_file() and entry.size is not None and final_path.stat().st_size == entry.size:
        return {
            "found": True,
            "already_present": True,
            "file_id": entry.id,
            "folder_id": folder_id,
            "path": str(final_path),
            "size_bytes": entry.size,
        }

    part_path = dest_path / f"{safe_name}.part"
    existing_bytes = part_path.stat().st_size if part_path.is_file() else 0
    if entry.size is not None:
        if existing_bytes > entry.size:
            part_path.unlink(missing_ok=True)
            existing_bytes = 0
        remaining_bytes = max(0, entry.size - existing_bytes)
        _check_free_disk_space(dest_path, remaining_bytes)

    download_url = validate_drive_url(
        f"{base}/files/{urllib.parse.quote(entry.id, safe='')}?alt=media",
        label="Drive download URL",
    )
    opener = _build_drive_opener(allow_media_redirects=True)
    attempt = 0
    while True:
        attempt += 1
        existing_bytes = part_path.stat().st_size if part_path.is_file() else 0
        if entry.size is not None and existing_bytes == entry.size and entry.size > 0:
            break

        headers = {"Authorization": f"Bearer {token}"}
        if existing_bytes > 0:
            headers["Range"] = f"bytes={existing_bytes}-"
        req = urllib.request.Request(download_url, headers=headers, method="GET")

        try:
            with opener.open(req, timeout=120.0) as resp:
                status_code = getattr(resp, "status", 200)
                if existing_bytes > 0 and status_code == 206:
                    mode = "ab"
                else:
                    mode = "wb"

                with open(part_path, mode) as out_f:
                    while True:
                        chunk = resp.read(chunk_bytes)
                        if not chunk:
                            break
                        out_f.write(chunk)
                    out_f.flush()
                    os.fsync(out_f.fileno())

            current_size = part_path.stat().st_size if part_path.is_file() else 0
            if entry.size is not None and current_size < entry.size:
                raise OSError(
                    f"Truncated Drive stream for {safe_name}: received {current_size} of {entry.size} bytes."
                )
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and part_path.is_file():
                part_path.unlink(missing_ok=True)
                if attempt < MAX_RETRIES:
                    continue
            if exc.code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES:
                time.sleep(min(2.0 ** (attempt - 1), 16.0))
                continue
            raise _classify_http_error(exc) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < MAX_RETRIES:
                time.sleep(min(2.0 ** (attempt - 1), 16.0))
                continue
            raise DriveCacheError(f"Drive cache download interrupted: {exc}") from exc

    downloaded_size = part_path.stat().st_size if part_path.is_file() else 0
    if entry.size is not None and downloaded_size != entry.size:
        raise DriveCacheError(
            f"Downloaded size mismatch for {safe_name}: expected {entry.size} bytes, got {downloaded_size}.",
            code="size_mismatch",
        )

    os.replace(part_path, final_path)
    return {
        "found": True,
        "already_present": False,
        "file_id": entry.id,
        "folder_id": folder_id,
        "path": str(final_path),
        "size_bytes": downloaded_size,
    }


def _parse_drive_range_end(range_header: Optional[str]) -> Optional[int]:
    if not range_header:
        return None
    match = re.search(r"bytes=\d+-(\d+)", range_header)
    if not match:
        return None
    return int(match.group(1))


def _query_resumable_upload_offset(
    session_url: str,
    total_size: int,
    token: str,
) -> tuple[int, Optional[str]]:
    validated_session = validate_drive_url(session_url, label="Drive upload session URL")
    opener = _build_drive_opener()
    req = urllib.request.Request(
        validated_session,
        data=b"",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Length": "0",
            "Content-Range": f"bytes */{total_size}",
        },
        method="PUT",
    )
    try:
        with opener.open(req, timeout=60.0) as resp:
            status_code = getattr(resp, "status", 200)
            raw_body = resp.read().decode("utf-8", errors="replace")
            completed_id: Optional[str] = None
            if status_code in (200, 201) and raw_body.strip():
                try:
                    parsed = json.loads(raw_body)
                    if isinstance(parsed, dict) and parsed.get("id"):
                        completed_id = str(parsed["id"])
                except json.JSONDecodeError:
                    pass
            end_byte = _parse_drive_range_end(resp.headers.get("Range"))
            if end_byte is not None:
                return (end_byte + 1, completed_id)
            return (total_size, completed_id)
    except urllib.error.HTTPError as exc:
        if exc.code == 308:
            end_byte = _parse_drive_range_end(exc.headers.get("Range"))
            return ((end_byte + 1) if end_byte is not None else 0, None)
        raise _classify_http_error(exc) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise DriveCacheError(f"Failed to query resumable upload offset: {exc}") from exc


def store_model_to_drive(
    *,
    token: str,
    filename: str,
    dest_dir: str = DEFAULT_DEST_DIR,
    folder_name: str = DEFAULT_FOLDER_NAME,
    api_base: Optional[str] = None,
    upload_base: Optional[str] = None,
    chunk_bytes: int = UPLOAD_CHUNK_BYTES,
) -> dict[str, Any]:
    """Upload a local NVMe GGUF file to Google Drive using resumable chunked upload."""
    safe_name = validate_gguf_filename(filename)
    dest_path = validate_local_nvme_dest(dest_dir)
    local_file = dest_path / safe_name
    if not local_file.is_file():
        raise DriveCacheError(
            f"Local model file not found at {local_file}; download before storing to Drive.",
            code="file_not_found",
        )

    total_size = local_file.stat().st_size
    if total_size <= 0:
        raise DriveCacheError(f"Local model file is empty: {local_file}", code="empty_file")

    base = validate_drive_url((api_base or DRIVE_API_BASE).rstrip("/"), label="DRIVE_API_BASE")
    up_base = validate_drive_url(
        (upload_base or DRIVE_UPLOAD_BASE).rstrip("/"), label="DRIVE_UPLOAD_BASE"
    )

    folder_id = find_or_create_cache_folder(token=token, folder_name=folder_name, api_base=base)
    existing = find_cached_file(token=token, folder_id=folder_id, filename=safe_name, api_base=base)
    if existing is not None and existing.size == total_size:
        return {
            "stored": True,
            "skipped": True,
            "file_id": existing.id,
            "folder_id": folder_id,
            "size_bytes": total_size,
        }

    metadata_bytes = json.dumps({"name": safe_name, "parents": [folder_id]}).encode("utf-8")
    init_url = f"{up_base}/files?uploadType=resumable&fields=id,name,size"
    opener = _build_drive_opener()
    init_req = urllib.request.Request(
        init_url,
        data=metadata_bytes,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
            "X-Upload-Content-Type": "application/octet-stream",
            "X-Upload-Content-Length": str(total_size),
        },
        method="POST",
    )
    try:
        with opener.open(init_req, timeout=60.0) as resp:
            session_url = resp.headers.get("Location")
    except urllib.error.HTTPError as exc:
        raise _classify_http_error(exc) from exc
    except urllib.error.URLError as exc:
        raise DriveCacheError(f"Failed to initiate Google Drive resumable upload: {exc}") from exc

    if not session_url:
        raise DriveCacheError("Google Drive resumable upload initiation missing Location header.")
    session_url = validate_drive_url(session_url, label="Drive upload Location header")

    offset = 0
    retries = 0
    uploaded_file_id: Optional[str] = None

    with open(local_file, "rb") as src_f:
        while offset < total_size:
            src_f.seek(offset)
            chunk = src_f.read(chunk_bytes)
            if not chunk:
                break
            chunk_len = len(chunk)
            end_byte = offset + chunk_len - 1
            put_req = urllib.request.Request(
                session_url,
                data=chunk,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(chunk_len),
                    "Content-Range": f"bytes {offset}-{end_byte}/{total_size}",
                },
                method="PUT",
            )
            try:
                with opener.open(put_req, timeout=180.0) as resp:
                    status_code = getattr(resp, "status", 200)
                    raw_body = resp.read().decode("utf-8", errors="replace")
                    if status_code in (200, 201):
                        try:
                            parsed = json.loads(raw_body) if raw_body.strip() else {}
                        except json.JSONDecodeError:
                            parsed = {}
                        if isinstance(parsed, dict) and parsed.get("id"):
                            uploaded_file_id = str(parsed["id"])
                        offset = total_size
                        break
                    offset = end_byte + 1
                    retries = 0
            except urllib.error.HTTPError as exc:
                if exc.code == 308:
                    range_end = _parse_drive_range_end(exc.headers.get("Range"))
                    new_offset = min(total_size, range_end + 1) if range_end is not None else 0
                    if new_offset > offset:
                        offset = new_offset
                        retries = 0
                    else:
                        retries += 1
                        if retries > MAX_RETRIES:
                            raise DriveCacheError(
                                f"Drive resumable upload stalled at offset {offset} (308 without progress).",
                                code="upload_stalled",
                            ) from exc
                        offset = new_offset
                        time.sleep(min(2.0 ** (retries - 1), 16.0))
                    continue
                if exc.code in (429, 500, 502, 503, 504) and retries < MAX_RETRIES:
                    retries += 1
                    time.sleep(min(2.0 ** (retries - 1), 16.0))
                    offset, completed_id = _query_resumable_upload_offset(
                        session_url, total_size, token
                    )
                    if completed_id:
                        uploaded_file_id = completed_id
                    continue
                raise _classify_http_error(exc) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if retries < MAX_RETRIES:
                    retries += 1
                    time.sleep(min(2.0 ** (retries - 1), 16.0))
                    offset, completed_id = _query_resumable_upload_offset(
                        session_url, total_size, token
                    )
                    if completed_id:
                        uploaded_file_id = completed_id
                    continue
                raise DriveCacheError(f"Drive resumable upload failed: {exc}") from exc

    if offset != total_size or not uploaded_file_id:
        raise DriveCacheError(
            f"Google Drive resumable upload did not complete cleanly "
            f"(uploaded {offset}/{total_size} bytes, file_id={uploaded_file_id!r}).",
            code="incomplete_upload",
        )

    return {
        "stored": True,
        "skipped": False,
        "file_id": uploaded_file_id,
        "folder_id": folder_id,
        "size_bytes": total_size,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="drive_cache.py",
        description="Restore or persist GGUF models between Google Drive and Colab local NVMe.",
        allow_abbrev=False,
    )
    parser.add_argument("--mode", required=True, choices=["restore", "store"])
    parser.add_argument("--filename", required=True, help="GGUF filename (e.g., model.gguf)")
    parser.add_argument("--dest-dir", default=DEFAULT_DEST_DIR, help="Local NVMe directory")
    parser.add_argument("--folder-name", default=DEFAULT_FOLDER_NAME, help="Google Drive cache folder")
    parser.add_argument(
        "--token-env",
        default=DEFAULT_TOKEN_ENV,
        help="Environment variable containing the Google Drive OAuth access token",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        token = resolve_drive_token(args.token_env)
        if args.mode == "restore":
            result = restore_model_from_drive(
                token=token,
                filename=args.filename,
                dest_dir=args.dest_dir,
                folder_name=args.folder_name,
            )
        else:
            result = store_model_to_drive(
                token=token,
                filename=args.filename,
                dest_dir=args.dest_dir,
                folder_name=args.folder_name,
            )
    except DriveCacheError as exc:
        if args.json:
            print(json.dumps({"error": exc.code, "message": str(exc)}))
        else:
            print(f"[drive_cache] ERROR ({exc.code}): {exc}", file=sys.stderr)
        return exc.exit_code

    if args.json:
        print(json.dumps(result))
    else:
        print(f"[drive_cache] {args.mode} OK: {result}")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
