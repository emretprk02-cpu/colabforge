#!/usr/bin/env python3
"""High-speed GGUF model downloader for Colab local NVMe storage (/content/models).

Models are strictly downloaded to local ephemeral NVMe storage (default: /content/models)
and NEVER to Google Drive (/content/drive), avoiding Drive I/O bottlenecks and quota waste.

Download strategies:
1. Primary: ``huggingface_hub.hf_hub_download`` when ``huggingface_hub`` is available.
2. Fallback / Direct: Real streaming HTTPS download from Hugging Face Hub with HTTP Range
   resume, atomic ``.part`` -> final rename, free disk space pre-flight checks, and
   Content-Length / SHA-256 verification.
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import posixpath
import shutil
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

DEFAULT_MODELS_DIR = "/content/models"
FORBIDDEN_DRIVE_PREFIX = "/content/drive"
HF_BASE_URL = "https://huggingface.co"
TRUSTED_HF_DOMAIN = "huggingface.co"
DEFAULT_HF_TOKEN_ENV = "HF_TOKEN"
CHUNK_SIZE_BYTES = 8 * 1024 * 1024  # 8 MiB streaming chunks for NVMe throughput
MIN_FREE_SPACE_BUFFER_BYTES = 512 * 1024 * 1024  # 512 MiB safety headroom
UNKNOWN_SIZE_MIN_FREE_BYTES = 1024 * 1024 * 1024  # 1 GiB minimum when size unknown
HTTP_TIMEOUT_SECONDS = 60
MAX_HTTP_RETRIES = 5


@dataclass(frozen=True)
class RemoteFileMetadata:
    url: str
    content_length: int | None
    etag_sha256: str | None


@dataclass(frozen=True)
class DownloadResult:
    ok: bool
    repo_id: str
    filename: str
    model_path: str
    size_bytes: int
    size_gb: float
    sha256: str | None
    method: str
    cached: bool
    elapsed_seconds: float
    avg_speed_mbps: float
    disk_free_gb_after: float


def _log(message: str) -> None:
    """Write operational logs to stderr so stdout remains clean for --json output."""
    sys.stderr.write(f"[download_model] {message}\n")
    sys.stderr.flush()


def validate_local_nvme_dest(dest_dir: str | Path) -> Path:
    """Validate that destination directory is local storage and NEVER under /content/drive."""
    raw = str(dest_dir).strip()
    if not raw:
        raise ValueError("Destination directory cannot be empty.")

    normalized_posix = posixpath.normpath(raw.replace("\\", "/"))
    if (
        normalized_posix == FORBIDDEN_DRIVE_PREFIX
        or normalized_posix.startswith(f"{FORBIDDEN_DRIVE_PREFIX}/")
    ):
        raise ValueError(
            f"Refusing to download model into Google Drive path '{dest_dir}'. "
            f"Models must be stored on local Colab NVMe disk (e.g., '{DEFAULT_MODELS_DIR}')."
        )

    resolved_path = Path(raw).expanduser().resolve()
    resolved_posix = posixpath.normpath(str(resolved_path).replace("\\", "/"))
    if (
        resolved_posix == FORBIDDEN_DRIVE_PREFIX
        or resolved_posix.startswith(f"{FORBIDDEN_DRIVE_PREFIX}/")
    ):
        raise ValueError(
            f"Resolved destination '{resolved_path}' points inside Google Drive. "
            f"Use local NVMe directory '{DEFAULT_MODELS_DIR}'."
        )

    return resolved_path


def validate_repo_and_filename(repo_id: str, filename: str) -> tuple[str, str, str]:
    """Validate Hugging Face repo_id and filename and return (repo_id, repo_filename, local_name)."""
    clean_repo = repo_id.strip().strip("/")
    parts = [p for p in clean_repo.split("/") if p]
    if len(parts) != 2 or any(p in {".", ".."} for p in parts):
        raise ValueError(
            f"Invalid Hugging Face repo_id '{repo_id}'. Expected format 'owner/repo-name'."
        )

    clean_filename = filename.strip().lstrip("/").replace("\\", "/")
    if not clean_filename:
        raise ValueError("Filename cannot be empty.")

    file_parts = clean_filename.split("/")
    if any(part in {"", ".", ".."} for part in file_parts):
        raise ValueError(f"Unsafe filename '{filename}': path traversal is not permitted.")

    local_basename = file_parts[-1]
    return clean_repo, clean_filename, local_basename


def build_hf_resolve_url(repo_id: str, filename: str, revision: str = "main") -> str:
    """Build the canonical Hugging Face Hub resolve URL."""
    encoded_repo = "/".join(urllib.parse.quote(seg, safe="") for seg in repo_id.split("/"))
    encoded_rev = urllib.parse.quote(revision, safe="")
    encoded_file = "/".join(urllib.parse.quote(seg, safe="") for seg in filename.split("/"))
    return f"{HF_BASE_URL}/{encoded_repo}/resolve/{encoded_rev}/{encoded_file}"


def _extract_sha256_from_etag(etag: str | None) -> str | None:
    """Extract a 64-character hex SHA-256 hash from Hugging Face X-Linked-Etag / ETag headers."""
    if not etag:
        return None
    cleaned = etag.strip().strip('"').strip("'")
    if cleaned.startswith("W/"):
        cleaned = cleaned[2:].strip().strip('"')
    if len(cleaned) == 64 and all(c in "0123456789abcdefABCDEF" for c in cleaned):
        return cleaned.lower()
    return None


def is_trusted_hf_host(url: str) -> bool:
    """Return True iff ``url`` uses HTTPS and targets huggingface.co or *.huggingface.co.

    Prevents leaking ``HF_TOKEN`` Authorization headers to external CDN/S3 hosts or
    downgraded HTTP endpoints.
    """
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme.lower() != "https":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False

    hostname = (parsed.hostname or "").lower().removesuffix(".")
    if not hostname or hostname.startswith(".") or ".." in hostname:
        return False

    return hostname == TRUSTED_HF_DOMAIN or hostname.endswith(f".{TRUSTED_HF_DOMAIN}")


def resolve_hf_token(
    explicit_token: str | None = None,
    token_env_var: str = DEFAULT_HF_TOKEN_ENV,
) -> str | None:
    """Resolve Hugging Face token from explicit in-process arg or environment variable."""
    raw: str | None = explicit_token
    if not raw:
        env_name = token_env_var.strip() if token_env_var else DEFAULT_HF_TOKEN_ENV
        raw = os.environ.get(env_name)
        if not raw and env_name == DEFAULT_HF_TOKEN_ENV:
            raw = os.environ.get("HUGGING_FACE_HUB_TOKEN")
    if not raw:
        return None
    cleaned = raw.strip()
    return cleaned or None


def _build_auth_headers(
    url: str,
    hf_token: str | None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build request headers, attaching Authorization ONLY for trusted HTTPS Hugging Face hosts."""
    headers = {
        "User-Agent": "colab-agent-ide/2.0 (nvme-downloader)",
    }
    if extra:
        for key, value in extra.items():
            if key.lower() != "authorization":
                headers[key] = value
    if hf_token and hf_token.strip() and is_trusted_hf_host(url):
        headers["Authorization"] = f"Bearer {hf_token.strip()}"
    return headers


def _validate_safe_https_url(url: str) -> None:
    """Block HTTP downgrades, userinfo, invalid ports, DNS failures, and non-global IPs."""
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme.lower() != "https":
        raise urllib.error.URLError(
            f"Refusing non-HTTPS URL or downgrade redirect: {url!r}"
        )
    if parsed.username is not None or parsed.password is not None:
        raise urllib.error.URLError("Refusing URL containing userinfo credentials.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise urllib.error.URLError(f"Invalid port in URL {url!r}: {exc}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise urllib.error.URLError(f"Out-of-range port {port} in URL {url!r}.")

    hostname = (parsed.hostname or "").lower().rstrip(".")
    if (
        not hostname
        or hostname == "localhost"
        or hostname.endswith(".local")
        or hostname.endswith(".internal")
    ):
        raise urllib.error.URLError(f"Refusing local/internal redirect target: {hostname!r}")

    try:
        addr = ipaddress.ip_address(hostname.strip("[]"))
    except ValueError:
        addr = None

    if addr is not None:
        if (
            not addr.is_global
            or addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_reserved
            or addr.is_multicast
            or addr.is_unspecified
        ):
            raise urllib.error.URLError(f"Refusing non-global/private/loopback IP: {hostname}")
        return

    try:
        infos = socket.getaddrinfo(hostname, port or 443, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise urllib.error.URLError(
            f"DNS resolution failed for target '{hostname}': {exc}"
        ) from exc
    if not infos:
        raise urllib.error.URLError(f"DNS resolution returned no addresses for '{hostname}'.")
    for _family, _type, _proto, _canon, sockaddr in infos:
        ip_str = sockaddr[0].split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if (
            not resolved_ip.is_global
            or resolved_ip.is_private
            or resolved_ip.is_loopback
            or resolved_ip.is_link_local
            or resolved_ip.is_reserved
            or resolved_ip.is_multicast
            or resolved_ip.is_unspecified
        ):
            raise urllib.error.URLError(
                f"Refusing target '{hostname}' resolving to non-global/private IP {ip_str}"
            )


class _AuthStrippingRedirectHandler(urllib.request.HTTPRedirectHandler):
    """
    Strip Authorization headers whenever HTTP redirects leave trusted Hugging Face hosts,
    block HTTP downgrades / private IP redirects, and capture X-Linked-Etag / X-Linked-Size
    from 30x redirect responses.
    """

    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_307

    def __init__(self) -> None:
        super().__init__()
        self.linked_etag: str | None = None
        self.linked_size: int | None = None

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> urllib.request.Request | None:
        if headers is not None and hasattr(headers, "get"):
            raw_etag = headers.get("X-Linked-Etag")  # type: ignore[union-attr]
            if isinstance(raw_etag, str) and raw_etag.strip() and not self.linked_etag:
                self.linked_etag = raw_etag.strip()
            raw_size = headers.get("X-Linked-Size")  # type: ignore[union-attr]
            if isinstance(raw_size, str) and raw_size.isdigit() and self.linked_size is None:
                self.linked_size = int(raw_size)

        _validate_safe_https_url(newurl)
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None:
            return None
        if not is_trusted_hf_host(redirected.full_url):
            for header_name in list(redirected.headers.keys()):
                if header_name.lower() == "authorization":
                    del redirected.headers[header_name]
            for header_name in list(redirected.unredirected_hdrs.keys()):
                if header_name.lower() == "authorization":
                    del redirected.unredirected_hdrs[header_name]
        return redirected


def _build_http_opener() -> tuple[urllib.request.OpenerDirector, _AuthStrippingRedirectHandler]:
    """Create a urllib opener that validates HTTPS redirects and strips Authorization off-domain."""
    handler = _AuthStrippingRedirectHandler()
    return urllib.request.build_opener(handler), handler


def probe_remote_metadata(
    url: str,
    hf_token: str | None = None,
    timeout: int = HTTP_TIMEOUT_SECONDS,
) -> RemoteFileMetadata:
    """Fetch remote Content-Length and LFS SHA-256 ETag from Hugging Face Hub."""
    _validate_safe_https_url(url)
    opener, redirect_handler = _build_http_opener()
    headers = _build_auth_headers(url, hf_token)
    req = urllib.request.Request(url, headers=headers, method="HEAD")
    content_length: int | None = None
    etag_sha256: str | None = None

    try:
        with opener.open(req, timeout=timeout) as resp:
            raw_len = (
                resp.headers.get("Content-Length")
                or resp.headers.get("X-Linked-Size")
                or (str(redirect_handler.linked_size) if redirect_handler.linked_size is not None else None)
            )
            if raw_len and raw_len.isdigit():
                content_length = int(raw_len)
            etag_sha256 = _extract_sha256_from_etag(
                resp.headers.get("X-Linked-Etag")
                or redirect_handler.linked_etag
                or resp.headers.get("ETag")
            )
            return RemoteFileMetadata(
                url=resp.geturl() or url,
                content_length=content_length,
                etag_sha256=etag_sha256,
            )
    except urllib.error.HTTPError as exc:
        if exc.code in {401, 403, 404}:
            raise RuntimeError(
                f"Hugging Face Hub rejected request for '{url}' with HTTP {exc.code}: {exc.reason}"
            ) from exc
        _log(f"HEAD probe returned HTTP {exc.code}; falling back to Range probe.")
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error probing '{url}': {exc.reason}") from exc

    # Fallback: Range: bytes=0-0 GET probe
    opener_r, redirect_handler_r = _build_http_opener()
    range_req = urllib.request.Request(
        url,
        headers=_build_auth_headers(url, hf_token, {"Range": "bytes=0-0"}),
        method="GET",
    )
    try:
        with opener_r.open(range_req, timeout=timeout) as resp:
            content_range = resp.headers.get("Content-Range", "")
            if "/" in content_range:
                total_str = content_range.rsplit("/", 1)[-1].strip()
                if total_str.isdigit():
                    content_length = int(total_str)
            if content_length is None:
                raw_len = (
                    resp.headers.get("Content-Length")
                    or resp.headers.get("X-Linked-Size")
                    or (
                        str(redirect_handler_r.linked_size)
                        if redirect_handler_r.linked_size is not None
                        else None
                    )
                )
                if raw_len and raw_len.isdigit():
                    content_length = int(raw_len)
            etag_sha256 = _extract_sha256_from_etag(
                resp.headers.get("X-Linked-Etag")
                or redirect_handler_r.linked_etag
                or resp.headers.get("ETag")
            )
            return RemoteFileMetadata(
                url=resp.geturl() or url,
                content_length=content_length,
                etag_sha256=etag_sha256,
            )
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Failed to probe remote model metadata at '{url}': {exc}") from exc


def check_disk_space(dest_dir: Path, required_bytes: int | None, already_on_disk: int = 0) -> int:
    """Ensure local NVMe disk has sufficient free space before writing model weights."""
    usage = shutil.disk_usage(dest_dir)
    free_bytes = usage.free

    if required_bytes is not None:
        remaining = max(0, required_bytes - max(0, already_on_disk))
        needed = remaining + MIN_FREE_SPACE_BUFFER_BYTES
    else:
        needed = UNKNOWN_SIZE_MIN_FREE_BYTES

    if free_bytes < needed:
        free_gb = free_bytes / (1024**3)
        needed_gb = needed / (1024**3)
        raise RuntimeError(
            f"Insufficient local disk space in '{dest_dir}': "
            f"{free_gb:.2f} GB free, need at least {needed_gb:.2f} GB "
            f"(including {MIN_FREE_SPACE_BUFFER_BYTES / (1024**2):.0f} MB safety buffer)."
        )
    return free_bytes


def compute_file_sha256(file_path: Path) -> str:
    """Compute SHA-256 digest of a file using streaming 8 MiB chunks."""
    digest = hashlib.sha256()
    with file_path.open("rb") as fh:
        while True:
            chunk = fh.read(CHUNK_SIZE_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _verify_file_integrity(
    file_path: Path,
    expected_size: int | None,
    expected_sha256: str | None,
    verify_sha256: bool,
) -> tuple[int, str | None]:
    """Verify file existence, non-zero size, expected Content-Length, and optional SHA-256."""
    if not file_path.exists():
        raise RuntimeError(f"Expected model file not found at '{file_path}'.")

    actual_size = file_path.stat().st_size
    if actual_size <= 0:
        raise RuntimeError(f"Downloaded file '{file_path}' is empty (0 bytes).")

    if expected_size is not None and actual_size != expected_size:
        raise RuntimeError(
            f"File size mismatch for '{file_path}': expected {expected_size} bytes, "
            f"got {actual_size} bytes."
        )

    computed_sha: str | None = None
    if expected_sha256 or verify_sha256:
        _log(f"Verifying SHA-256 checksum for '{file_path.name}'...")
        computed_sha = compute_file_sha256(file_path)
        if expected_sha256 and computed_sha.lower() != expected_sha256.lower():
            raise RuntimeError(
                f"SHA-256 mismatch for '{file_path}': expected {expected_sha256.lower()}, "
                f"got {computed_sha.lower()}."
            )

    return actual_size, computed_sha


def _download_via_hf_hub(
    repo_id: str,
    repo_filename: str,
    dest_dir: Path,
    final_path: Path,
    revision: str,
    hf_token: str | None,
    force: bool,
) -> Path | None:
    """Download using huggingface_hub.hf_hub_download if installed; return None if unavailable."""
    try:
        from huggingface_hub import hf_hub_download  # type: ignore[import-not-found]
    except ImportError:
        return None

    _log(f"Using huggingface_hub.hf_hub_download for {repo_id}/{repo_filename} -> {dest_dir}")
    downloaded_str = hf_hub_download(
        repo_id=repo_id,
        filename=repo_filename,
        revision=revision,
        local_dir=str(dest_dir),
        token=hf_token,
        force_download=force,
    )
    downloaded_path = Path(downloaded_str)

    # Ensure final_path exists as a direct local NVMe file at dest_dir / local_basename without duplicating GBs
    source_real = downloaded_path.resolve()
    if source_real != final_path.resolve():
        try:
            os.replace(source_real, final_path)
        except OSError:
            part_path = final_path.with_name(f"{final_path.name}.part")
            shutil.copyfile(source_real, part_path)
            os.replace(part_path, final_path)
            if source_real.is_file() and final_path.parent in source_real.parents:
                source_real.unlink(missing_ok=True)
    elif downloaded_path.is_symlink():
        part_path = final_path.with_name(f"{final_path.name}.part")
        shutil.copyfile(source_real, part_path)
        os.replace(part_path, final_path)

    return final_path


def _download_via_http_stream(
    url: str,
    final_path: Path,
    expected_size: int | None,
    hf_token: str | None,
    force: bool,
    timeout: int = HTTP_TIMEOUT_SECONDS,
    resolve_url: str | None = None,
) -> Path:
    """Download file via streaming HTTPS with HTTP Range resume and atomic .part -> final move."""
    part_path = final_path.with_name(f"{final_path.name}.part")
    if force and part_path.exists():
        part_path.unlink()

    opener, _ = _build_http_opener()
    canonical_resolve_url = resolve_url or url
    _validate_safe_https_url(url)
    _validate_safe_https_url(canonical_resolve_url)
    last_error: Exception | None = None

    for attempt in range(1, MAX_HTTP_RETRIES + 1):
        # Always re-resolve via HF Hub on retries so expired signed CDN URLs are refreshed
        attempt_url = url if attempt == 1 else canonical_resolve_url
        _validate_safe_https_url(attempt_url)
        scoped_token = hf_token if is_trusted_hf_host(attempt_url) else None
        resume_offset = part_path.stat().st_size if part_path.exists() else 0

        if expected_size is not None:
            if resume_offset == expected_size:
                _log(f"Partial file '{part_path.name}' already complete ({expected_size} bytes).")
                os.replace(part_path, final_path)
                return final_path
            if resume_offset > expected_size:
                _log("Existing .part file exceeds remote size; restarting clean download.")
                part_path.unlink()
                resume_offset = 0

        extra_headers: dict[str, str] = {}
        if resume_offset > 0:
            extra_headers["Range"] = f"bytes={resume_offset}-"
            _log(
                f"Resuming download at {resume_offset / (1024**2):.1f} MiB "
                f"(attempt {attempt}/{MAX_HTTP_RETRIES})"
            )
        else:
            _log(f"Starting streaming HTTPS download (attempt {attempt}/{MAX_HTTP_RETRIES}): {attempt_url}")

        req = urllib.request.Request(
            attempt_url,
            headers=_build_auth_headers(attempt_url, scoped_token, extra_headers),
            method="GET",
        )

        try:
            with opener.open(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if status == 206 and resume_offset > 0:
                    mode = "ab"
                    bytes_written = resume_offset
                else:
                    if resume_offset > 0:
                        _log("Remote server returned 200 OK instead of 206; writing from byte 0.")
                    mode = "wb"
                    bytes_written = 0

                if expected_size is None:
                    raw_len = resp.headers.get("Content-Length")
                    if raw_len and raw_len.isdigit():
                        expected_size = int(raw_len) + (resume_offset if mode == "ab" else 0)

                last_report_time = time.monotonic()
                stream_start_time = last_report_time
                session_bytes = 0

                with part_path.open(mode) as fh:
                    while True:
                        chunk = resp.read(CHUNK_SIZE_BYTES)
                        if not chunk:
                            break
                        fh.write(chunk)
                        chunk_len = len(chunk)
                        bytes_written += chunk_len
                        session_bytes += chunk_len

                        now = time.monotonic()
                        if now - last_report_time >= 2.0:
                            elapsed = max(0.001, now - stream_start_time)
                            speed_mb_s = (session_bytes / (1024**2)) / elapsed
                            if expected_size and expected_size > 0:
                                pct = (bytes_written / expected_size) * 100.0
                                _log(
                                    f"Progress: {bytes_written / (1024**2):.1f} / "
                                    f"{expected_size / (1024**2):.1f} MiB ({pct:.1f}%) "
                                    f"@ {speed_mb_s:.1f} MiB/s"
                                )
                            else:
                                _log(
                                    f"Progress: {bytes_written / (1024**2):.1f} MiB "
                                    f"@ {speed_mb_s:.1f} MiB/s"
                                )
                            last_report_time = now

                    fh.flush()
                    os.fsync(fh.fileno())

            if expected_size is not None and bytes_written < expected_size:
                raise OSError(
                    f"Truncated stream: received {bytes_written} of {expected_size} bytes."
                )

            os.replace(part_path, final_path)
            return final_path

        except urllib.error.HTTPError as exc:
            if exc.code == 416 and part_path.exists():
                _log("HTTP 416 Range Not Satisfiable; resetting .part file and retrying.")
                part_path.unlink()
                last_error = exc
            elif exc.code == 403 and not is_trusted_hf_host(attempt_url) and attempt < MAX_HTTP_RETRIES:
                _log("CDN signed URL returned HTTP 403; re-resolving via Hugging Face Hub.")
                last_error = exc
            elif exc.code in {401, 403, 404}:
                raise RuntimeError(
                    f"Download failed with HTTP {exc.code} ({exc.reason}) for '{attempt_url}'."
                ) from exc
            else:
                last_error = exc
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            last_error = exc

        if attempt < MAX_HTTP_RETRIES:
            backoff = min(15.0, 2.0 ** (attempt - 1))
            _log(f"Transient error ({last_error}); retrying in {backoff:.1f}s...")
            time.sleep(backoff)

    raise RuntimeError(
        f"Failed to download '{canonical_resolve_url}' after {MAX_HTTP_RETRIES} attempts: {last_error}"
    )


def download_model(
    repo_id: str,
    filename: str,
    dest_dir: str | Path = DEFAULT_MODELS_DIR,
    revision: str = "main",
    hf_token: str | None = None,
    expected_sha256: str | None = None,
    verify_sha256: bool = False,
    force: bool = False,
    prefer_hf_hub: bool = True,
) -> DownloadResult:
    """Download a GGUF model to local Colab NVMe storage with validation and verification."""
    start_time = time.monotonic()

    resolved_dest = validate_local_nvme_dest(dest_dir)
    clean_repo, repo_filename, local_basename = validate_repo_and_filename(repo_id, filename)
    resolved_dest.mkdir(parents=True, exist_ok=True)
    final_path = resolved_dest / local_basename
    part_path = final_path.with_name(f"{final_path.name}.part")

    token = resolve_hf_token(explicit_token=hf_token)
    resolve_url = build_hf_resolve_url(clean_repo, repo_filename, revision=revision)

    metadata = probe_remote_metadata(resolve_url, hf_token=token)
    effective_sha256 = expected_sha256 or (metadata.etag_sha256 if verify_sha256 else None)

    # Check whether valid cached model already exists on NVMe
    if final_path.exists() and not force:
        try:
            size_bytes, sha = _verify_file_integrity(
                final_path,
                expected_size=metadata.content_length,
                expected_sha256=effective_sha256,
                verify_sha256=verify_sha256,
            )
            elapsed = max(0.001, time.monotonic() - start_time)
            free_after_gb = shutil.disk_usage(resolved_dest).free / (1024**3)
            _log(f"Model already present and verified at '{final_path}' ({size_bytes / (1024**3):.2f} GB).")
            return DownloadResult(
                ok=True,
                repo_id=clean_repo,
                filename=repo_filename,
                model_path=str(final_path),
                size_bytes=size_bytes,
                size_gb=round(size_bytes / (1024**3), 3),
                sha256=sha,
                method="cache",
                cached=True,
                elapsed_seconds=round(elapsed, 3),
                avg_speed_mbps=0.0,
                disk_free_gb_after=round(free_after_gb, 3),
            )
        except RuntimeError as exc:
            _log(f"Existing model failed verification ({exc}); re-downloading.")

    existing_partial = part_path.stat().st_size if part_path.exists() and not force else 0
    check_disk_space(resolved_dest, metadata.content_length, already_on_disk=existing_partial)

    method = "http_stream"
    downloaded_path: Path | None = None
    if prefer_hf_hub:
        try:
            downloaded_path = _download_via_hf_hub(
                repo_id=clean_repo,
                repo_filename=repo_filename,
                dest_dir=resolved_dest,
                final_path=final_path,
                revision=revision,
                hf_token=token,
                force=force,
            )
            if downloaded_path is not None:
                method = "hf_hub_download"
        except Exception as exc:
            _log(f"huggingface_hub download failed ({exc}); falling back to direct HTTPS stream.")
            downloaded_path = None

    if downloaded_path is None:
        downloaded_path = _download_via_http_stream(
            url=metadata.url,
            final_path=final_path,
            expected_size=metadata.content_length,
            hf_token=token,
            force=force,
            resolve_url=resolve_url,
        )
        method = "http_stream"

    try:
        size_bytes, sha = _verify_file_integrity(
            downloaded_path,
            expected_size=metadata.content_length,
            expected_sha256=expected_sha256 or (metadata.etag_sha256 if verify_sha256 else None),
            verify_sha256=verify_sha256,
        )
    except RuntimeError:
        if downloaded_path.exists():
            downloaded_path.unlink()
        raise

    elapsed = max(0.001, time.monotonic() - start_time)
    avg_speed_mbps = (size_bytes / (1024**2)) / elapsed
    free_after_gb = shutil.disk_usage(resolved_dest).free / (1024**3)
    _log(
        f"Download complete: '{downloaded_path}' ({size_bytes / (1024**3):.2f} GB) "
        f"in {elapsed:.1f}s ({avg_speed_mbps:.1f} MiB/s)."
    )

    return DownloadResult(
        ok=True,
        repo_id=clean_repo,
        filename=repo_filename,
        model_path=str(downloaded_path),
        size_bytes=size_bytes,
        size_gb=round(size_bytes / (1024**3), 3),
        sha256=sha,
        method=method,
        cached=False,
        elapsed_seconds=round(elapsed, 3),
        avg_speed_mbps=round(avg_speed_mbps, 2),
        disk_free_gb_after=round(free_after_gb, 3),
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Download GGUF models from Hugging Face Hub directly to Colab local NVMe.",
        allow_abbrev=False,
    )
    parser.add_argument("--repo-id", required=True, help="Hugging Face repo ID (owner/repo)")
    parser.add_argument("--filename", required=True, help="GGUF filename inside the repository")
    parser.add_argument(
        "--dest-dir",
        default=DEFAULT_MODELS_DIR,
        help=f"Local NVMe destination directory (default: {DEFAULT_MODELS_DIR}; never /content/drive)",
    )
    parser.add_argument("--revision", default="main", help="Hugging Face git revision (default: main)")
    parser.add_argument(
        "--hf-token-env",
        default=DEFAULT_HF_TOKEN_ENV,
        help=(
            f"Environment variable name containing optional Hugging Face API token "
            f"(default: {DEFAULT_HF_TOKEN_ENV}; never pass raw secrets on CLI argv)"
        ),
    )
    parser.add_argument(
        "--expected-sha256",
        default=None,
        help="Optional expected SHA-256 hex digest to validate after download",
    )
    parser.add_argument(
        "--verify-sha256",
        action="store_true",
        help="Compute and verify SHA-256 against expected digest or Hugging Face LFS ETag",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Force re-download even if a verified local copy exists",
    )
    parser.add_argument(
        "--no-hf-hub",
        action="store_true",
        help="Bypass huggingface_hub and use direct streaming HTTPS with Range resume",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON result to stdout",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        resolved_token = resolve_hf_token(token_env_var=args.hf_token_env)
        result = download_model(
            repo_id=args.repo_id,
            filename=args.filename,
            dest_dir=args.dest_dir,
            revision=args.revision,
            hf_token=resolved_token,
            expected_sha256=args.expected_sha256,
            verify_sha256=args.verify_sha256,
            force=args.force,
            prefer_hf_hub=not args.no_hf_hub,
        )
    except (ValueError, RuntimeError, OSError, TimeoutError, urllib.error.URLError) as exc:
        if args.json_output:
            sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}, indent=2) + "\n")
        else:
            _log(f"ERROR: {exc}")
        return 1

    if args.json_output:
        sys.stdout.write(json.dumps(asdict(result), indent=2) + "\n")
    else:
        print(result.model_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
