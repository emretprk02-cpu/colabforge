#!/usr/bin/env python3
"""Isolated OS-process launcher and VRAM-aware lifecycle manager for ``llama-server``.

Key architectural guarantees:
1. Process isolation: NEVER loads model weights into the Python notebook kernel.
   Launches ``llama-server`` in a detached OS session (``subprocess.Popen(..., start_new_session=True)``)
   with PID tracking (``/tmp/llama_server.pid``) and dedicated log capture (``/tmp/llama_server.log``).
2. Zero-OOM dynamic context sizing: Queries real GPU memory directly via
   ``nvidia-smi --query-gpu=name,memory.total,memory.free --format=csv,noheader,nounits``,
   subtracts actual GGUF weight size and 1.5 GB CUDA workspace overhead, and computes a
   safe ``q8_0`` KV-cache context length (multiples of 1024 in [2048, 32768]).
3. Health readiness gate: Polls ``GET http://127.0.0.1:8080/health`` until ready;
   cleanly terminates the child OS process on crash or timeout.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
DEFAULT_NGL = 99
DEFAULT_CUDA_OVERHEAD_GB = 1.5
MIN_CTX = 2048
MIN_CONTEXT_LENGTH = 4096
MAX_CTX = 32768
CTX_STEP = 1024

_OOM_ERROR_RE = re.compile(
    r"out of memory|cudamalloc|failed to allocate|ggml_assert.*alloc|insufficient memory",
    re.IGNORECASE,
)
_FLASH_ATTN_ERROR_RE = re.compile(
    r"(?:error|invalid|unknown|unrecognized|unsupported|not\s+supported|not\s+available|unavailable|failed|abort|assert|cannot|unable)"
    r"[^\n]*(?:--flash[-_]attn|flash[-_ ]attn(?:ention)?)"
    r"|(?:--flash[-_]attn|flash[-_ ]attn(?:ention)?)"
    r"[^\n]*(?:error|invalid|unknown|unrecognized|unsupported|not\s+supported|not\s+available|unavailable|failed|abort|assert|cannot|unable|requires)",
    re.IGNORECASE,
)

DEFAULT_PID_FILE = "/tmp/llama_server.pid"
DEFAULT_LOG_FILE = "/tmp/llama_server.log"
DEFAULT_HEALTH_TIMEOUT_SECONDS = 180
DEFAULT_HEALTH_POLL_INTERVAL_SECONDS = 1.0
DEFAULT_STOP_GRACE_SECONDS = 10.0

NVIDIA_SMI_CMD = [
    "nvidia-smi",
    "--query-gpu=name,memory.total,memory.free",
    "--format=csv,noheader,nounits",
]

COMMON_LLAMA_SERVER_PATHS = (
    "/content/bin/llama-server",
    "/usr/local/bin/llama-server",
    "/content/llama.cpp/build/bin/llama-server",
    "/opt/llama.cpp/bin/llama-server",
    "/usr/bin/llama-server",
)
DEFAULT_LLAMA_BIN_DIR = "/content/bin"
LLAMA_CPP_RELEASES_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=15"
_TRUSTED_RELEASE_HOSTS = ("api.github.com", "github.com", "githubusercontent.com")


class InsufficientVRAMError(RuntimeError):
    """Raised when available GPU VRAM cannot safely host the model + minimum KV cache."""


@dataclass(frozen=True)
class GpuMemoryInfo:
    name: str
    memory_total_mb: int
    memory_free_mb: int
    vram_total_gb: float
    vram_free_gb: float
    vram_used_gb: float


@dataclass(frozen=True)
class DynamicContextPlan:
    dynamic_ctx: int
    free_vram_gb: float
    model_weight_gb: float
    cuda_overhead_gb: float
    available_kv_vram_gb: float
    estimated_kv_gb_per_token: float
    estimated_kv_cache_gb: float
    vram_headroom_after_gb: float


@dataclass(frozen=True)
class ServerStartResult:
    ok: bool
    pid: int
    model_path: str
    host: str
    port: int
    health_url: str
    base_url: str
    dynamic_ctx: int
    gpu_name: str
    vram_total_gb: float
    vram_free_gb: float
    model_weight_gb: float
    estimated_kv_cache_gb: float
    pid_file: str
    log_file: str
    command: list[str]
    startup_seconds: float


def _log(message: str) -> None:
    sys.stderr.write(f"[start_llama_server] {message}\n")
    sys.stderr.flush()


def _write_text_atomic(path: Path, content: str) -> None:
    """Atomically write text to a file via temporary file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def parse_nvidia_smi_output(raw_output: str, gpu_index: int = 0) -> GpuMemoryInfo:
    """Parse ``nvidia-smi --query-gpu=name,memory.total,memory.free --format=csv,noheader,nounits``."""
    lines = [line.strip() for line in raw_output.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("nvidia-smi returned empty output; no NVIDIA GPU detected.")
    if gpu_index < 0 or gpu_index >= len(lines):
        raise ValueError(f"Requested GPU index {gpu_index} out of range (detected {len(lines)} GPU(s)).")

    fields = [part.strip() for part in lines[gpu_index].split(",")]
    if len(fields) < 3:
        raise RuntimeError(f"Unexpected nvidia-smi CSV format: '{lines[gpu_index]}'")

    gpu_name = fields[0]
    try:
        total_mb = int(float(fields[1]))
        free_mb = int(float(fields[2]))
    except ValueError as exc:
        raise RuntimeError(f"Failed to parse nvidia-smi memory values from '{lines[gpu_index]}'") from exc

    if total_mb <= 0 or free_mb < 0:
        raise RuntimeError(f"Invalid GPU memory metrics reported by nvidia-smi: total={total_mb}MB, free={free_mb}MB")

    total_gb = round(total_mb / 1024.0, 3)
    free_gb = round(free_mb / 1024.0, 3)
    used_gb = round(max(0.0, total_gb - free_gb), 3)

    return GpuMemoryInfo(
        name=gpu_name,
        memory_total_mb=total_mb,
        memory_free_mb=free_mb,
        vram_total_gb=total_gb,
        vram_free_gb=free_gb,
        vram_used_gb=used_gb,
    )


def query_gpu_memory(gpu_index: int = 0) -> GpuMemoryInfo:
    """Execute real ``nvidia-smi`` and return live GPU hardware and free VRAM metrics."""
    try:
        proc = subprocess.run(
            NVIDIA_SMI_CMD,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "nvidia-smi executable not found. A Colab NVIDIA GPU runtime is required."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Timed out querying GPU memory via nvidia-smi.") from exc

    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        raise RuntimeError(f"nvidia-smi exited with code {proc.returncode}: {stderr}")

    return parse_nvidia_smi_output(proc.stdout, gpu_index=gpu_index)


def estimate_q8_kv_gb_per_token(model_weight_gb: float) -> float:
    """Conservatively estimate q8_0 KV-cache + activation VRAM cost in GB per context token.

    Based on transformer KV-cache footprint ``2 * n_layers * n_kv_heads * head_dim * 1.0625`` bytes
    for ``q8_0`` quantization, scaled conservatively by model weight class so GQA and standard
    architectures never OOM at runtime.
    """
    if model_weight_gb <= 0:
        raise ValueError("model_weight_gb must be positive.")
    if model_weight_gb <= 6.0:
        # ~3B–8B Q4_K_M class (~100 KB/token conservative q8_0 budget)
        return 0.00010
    if model_weight_gb <= 12.0:
        # ~12B–16B Q4_K_M class (~180 KB/token conservative q8_0 budget)
        return 0.00018
    if model_weight_gb <= 24.0:
        # ~27B–34B Q4_K_M class (~280 KB/token conservative q8_0 budget)
        return 0.00028
    # ~70B+ Q4_K_M class (~400 KB/token conservative q8_0 budget)
    return 0.00040


def calculate_dynamic_ctx(
    free_vram_gb: float,
    model_weight_gb: float,
    cuda_overhead_gb: float = DEFAULT_CUDA_OVERHEAD_GB,
    kv_gb_per_token: float | None = None,
    min_ctx: int = MIN_CTX,
    max_ctx: int = MAX_CTX,
    step: int = CTX_STEP,
    requested_ctx: int | None = None,
) -> DynamicContextPlan:
    """Compute a zero-OOM dynamic ``llama-server`` context length (-c) in [2048, 32768].

    Formula:
        ``available_kv_vram_gb = free_vram_gb - model_weight_gb - cuda_overhead_gb``
        ``raw_ctx = floor(available_kv_vram_gb / kv_gb_per_token / step) * step``
    Clamped to ``[min_ctx, max_ctx]`` (default 2048–32768, 1024-token steps).
    Raises ``InsufficientVRAMError`` if even ``min_ctx`` does not fit safely.
    """
    if free_vram_gb <= 0:
        raise InsufficientVRAMError(f"Reported free VRAM ({free_vram_gb:.2f} GB) is not positive.")
    if model_weight_gb <= 0:
        raise ValueError(f"model_weight_gb must be positive, got {model_weight_gb}.")
    if cuda_overhead_gb < 0:
        raise ValueError(f"cuda_overhead_gb cannot be negative, got {cuda_overhead_gb}.")
    if step <= 0 or min_ctx < step or max_ctx < min_ctx:
        raise ValueError(f"Invalid context bounds: min={min_ctx}, max={max_ctx}, step={step}.")

    kv_per_tok = kv_gb_per_token if kv_gb_per_token is not None else estimate_q8_kv_gb_per_token(model_weight_gb)
    if kv_per_tok <= 0:
        raise ValueError(f"kv_gb_per_token must be positive, got {kv_per_tok}.")

    available_kv_gb = free_vram_gb - model_weight_gb - cuda_overhead_gb
    min_required_kv_gb = min_ctx * kv_per_tok
    min_total_vram_gb = model_weight_gb + cuda_overhead_gb + min_required_kv_gb

    if available_kv_gb < min_required_kv_gb:
        raise InsufficientVRAMError(
            f"Insufficient free VRAM for zero-OOM launch: free={free_vram_gb:.2f} GB, "
            f"minimum required={min_total_vram_gb:.2f} GB "
            f"(weights={model_weight_gb:.2f} GB + cuda_overhead={cuda_overhead_gb:.2f} GB "
            f"+ min_q8_kv[{min_ctx}]={min_required_kv_gb:.2f} GB)."
        )

    raw_tokens = int(available_kv_gb / kv_per_tok)
    aligned_tokens = (raw_tokens // step) * step
    safe_ctx = max(min_ctx, min(max_ctx, aligned_tokens))

    if requested_ctx is not None:
        if requested_ctx < min_ctx:
            raise ValueError(f"requested_ctx ({requested_ctx}) cannot be smaller than min_ctx ({min_ctx}).")
        aligned_requested = max(min_ctx, (requested_ctx // step) * step)
        safe_ctx = min(safe_ctx, aligned_requested)

    estimated_kv_gb = round(safe_ctx * kv_per_tok, 3)
    headroom_after_gb = round(available_kv_gb - estimated_kv_gb, 3)

    return DynamicContextPlan(
        dynamic_ctx=safe_ctx,
        free_vram_gb=round(free_vram_gb, 3),
        model_weight_gb=round(model_weight_gb, 3),
        cuda_overhead_gb=round(cuda_overhead_gb, 3),
        available_kv_vram_gb=round(available_kv_gb, 3),
        estimated_kv_gb_per_token=kv_per_tok,
        estimated_kv_cache_gb=estimated_kv_gb,
        vram_headroom_after_gb=headroom_after_gb,
    )


def find_llama_server_binary(explicit_bin: str | None = None) -> str:
    """Locate the real ``llama-server`` executable on disk or PATH."""
    if explicit_bin:
        resolved = shutil.which(explicit_bin) or (explicit_bin if os.path.isfile(explicit_bin) else None)
        if not resolved:
            raise FileNotFoundError(f"Specified llama-server binary not found: '{explicit_bin}'")
        return resolved

    found_on_path = shutil.which("llama-server")
    if found_on_path:
        return found_on_path

    for candidate in COMMON_LLAMA_SERVER_PATHS:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate

    raise FileNotFoundError(
        "Could not locate 'llama-server' executable in PATH or standard install locations "
        f"({', '.join(COMMON_LLAMA_SERVER_PATHS)})."
    )


def _is_trusted_release_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme.lower() != "https" or parsed.username is not None or parsed.password is not None:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port not in (None, 443):
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    return any(host == d or host.endswith(f".{d}") for d in _TRUSTED_RELEASE_HOSTS)


class _ReleaseRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Ensure GitHub release API and asset redirects stay on trusted HTTPS origins."""

    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_307

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> urllib.request.Request | None:
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None:
            return None
        for header_name in list(redirected.headers.keys()):
            if header_name.lower() == "authorization":
                del redirected.headers[header_name]
        for header_name in list(redirected.unredirected_hdrs.keys()):
            if header_name.lower() == "authorization":
                del redirected.unredirected_hdrs[header_name]
        if not _is_trusted_release_url(redirected.full_url):
            raise urllib.error.URLError(
                f"Blocked redirect to untrusted release URL: {redirected.full_url}"
            )
        return redirected


def _build_release_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_ReleaseRedirectHandler())


def _is_safe_so_basename(name: str) -> bool:
    if (
        not name
        or "/" in name
        or "\\" in name
        or ".." in name
        or name in (".", "..")
    ):
        return False
    return name.endswith(".so") or ".so." in name


def _extract_release_archive(archive_path: Path, bin_dir: Path) -> None:
    """Extract llama-server, shared .so libraries, and safe intra-archive .so SONAME symlinks."""
    resolved_bin_dir = bin_dir.resolve()
    extracted_files: set[str] = set()
    pending_symlinks: list[tuple[str, str]] = []

    with tarfile.open(archive_path, "r:gz") as tar:
        for member in tar.getmembers():
            if ".." in member.name:
                continue
            member_name = Path(member.name).name
            if not member_name or member_name in (".", ".."):
                continue

            if member.issym():
                target_name = member.linkname.strip()
                if _is_safe_so_basename(member_name) and _is_safe_so_basename(target_name):
                    pending_symlinks.append((member_name, target_name))
                continue

            if not member.isfile() or member.islnk():
                continue

            if member_name == "llama-server" or _is_safe_so_basename(member_name):
                extracted = tar.extractfile(member)
                if extracted is None:
                    continue
                dst = bin_dir / member_name
                tmp_dst = bin_dir / f".{member_name}.tmp"
                with tmp_dst.open("wb") as dst_f:
                    shutil.copyfileobj(extracted, dst_f)
                os.chmod(tmp_dst, 0o755)
                os.replace(tmp_dst, dst)
                extracted_files.add(member_name)

    known_names = extracted_files | {link_name for link_name, _ in pending_symlinks}
    symlink_map = dict(pending_symlinks)
    created_links: list[Path] = []
    for link_name, target_name in pending_symlinks:
        if target_name not in known_names:
            continue
        dst = bin_dir / link_name
        if dst.exists() and not dst.is_symlink():
            continue
        tmp_link = bin_dir / f".{link_name}.tmp"
        tmp_link.unlink(missing_ok=True)
        try:
            os.symlink(target_name, tmp_link)
            os.replace(tmp_link, dst)
            created_links.append(dst)
        except OSError:
            tmp_link.unlink(missing_ok=True)
            resolved_name = target_name
            for _ in range(10):
                if resolved_name in extracted_files or resolved_name not in symlink_map:
                    break
                resolved_name = symlink_map[resolved_name]
            src_target = bin_dir / resolved_name
            if src_target.is_file():
                shutil.copy2(src_target, tmp_link)
                os.replace(tmp_link, dst)

    for link_path in created_links:
        try:
            resolved_target = link_path.resolve(strict=True)
            if resolved_target.parent != resolved_bin_dir or not resolved_target.is_file():
                link_path.unlink(missing_ok=True)
        except OSError:
            link_path.unlink(missing_ok=True)


def _detect_driver_cuda_version() -> tuple[int, int] | None:
    """Query ``nvidia-smi`` (short timeout) and parse ``CUDA Version: <major>.<minor>``."""
    try:
        proc = subprocess.run(
            ["nvidia-smi"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    output = f"{proc.stdout}\n{proc.stderr}"
    match = re.search(r"CUDA Version:\s*(\d+)\.(\d+)", output, re.IGNORECASE)
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)))


def _parse_asset_cuda_version(name: str) -> tuple[int, int] | None:
    """Extract ``(major, minor)`` CUDA toolkit version from a release asset filename."""
    match = re.search(r"cuda-(?P<maj>\d+)\.(?P<min>\d+)", name)
    if match:
        return (int(match.group("maj")), int(match.group("min")))
    match = re.search(r"(?:^|[-_])cu(?P<maj>\d+)\.(?P<min>\d+)(?:[-_.]|$)", name)
    if match:
        return (int(match.group("maj")), int(match.group("min")))
    match = re.search(r"(?:^|[-_])cu(?P<maj>1\d)(?P<min>\d)(?:[-_.]|$)", name)
    if match:
        return (int(match.group("maj")), int(match.group("min")))
    match = re.search(r"(?:^|[-_])cu(?P<maj>\d{2})(?:[-_.]|$)", name)
    if match:
        return (int(match.group("maj")), 0)
    return None


def _find_companion_cudart_url(
    release: dict[str, object],
    cuda_ver: tuple[int, int] | None,
    arch_token: str,
) -> str | None:
    """Find matching companion ``cudart-llama-*`` or ``cudart-*`` archive in the same release."""
    assets = release.get("assets") or []
    cudart_llama_url: str | None = None
    cudart_generic_url: str | None = None
    ver_token = f"cuda-{cuda_ver[0]}.{cuda_ver[1]}" if cuda_ver is not None else None

    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name", "")).lower()
        dl_url = str(asset.get("browser_download_url", ""))
        if not dl_url or not _is_trusted_release_url(dl_url):
            continue
        if not (name.endswith(".tar.gz") or name.endswith(".tgz")):
            continue
        if not (name.startswith("cudart-llama-") or name.startswith("cudart-")):
            continue
        if "ubuntu" not in name or arch_token not in name:
            continue
        if cuda_ver is not None:
            asset_ver = _parse_asset_cuda_version(name)
            if (ver_token not in name) and (asset_ver != cuda_ver):
                continue
        elif "cuda" not in name:
            continue
        if name.startswith("cudart-llama-"):
            cudart_llama_url = dl_url
            break
        if cudart_generic_url is None:
            cudart_generic_url = dl_url

    return cudart_llama_url or cudart_generic_url


def _has_missing_shared_libs(targets: list[Path], env: dict[str, str]) -> bool:
    """Return True if ``ldd`` reports ``not found`` for any target binary/shared library."""
    for target in targets:
        if not target.exists():
            continue
        try:
            proc = subprocess.run(
                ["ldd", str(target)],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                env=env,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        output = f"{proc.stdout}\n{proc.stderr}"
        if "not found" in output.lower():
            return True
    return False


def provision_llama_server_binary(install_dir: str | Path = DEFAULT_LLAMA_BIN_DIR) -> str:
    """
    Download and install prebuilt Linux ``llama-server`` binary into ``/content/bin/llama-server``
    from official ``ggml-org/llama.cpp`` GitHub releases when missing on a clean Colab VM.
    """
    if platform.system() != "Linux":
        raise FileNotFoundError(
            "Automatic llama-server binary provisioning is only supported on Linux Colab VMs."
        )

    if not _is_trusted_release_url(LLAMA_CPP_RELEASES_API):
        raise urllib.error.URLError(
            f"Untrusted llama.cpp releases API URL: {LLAMA_CPP_RELEASES_API}"
        )

    bin_dir = Path(install_dir)
    bin_dir.mkdir(parents=True, exist_ok=True)
    target_bin = bin_dir / "llama-server"
    opener = _build_release_opener()

    req = urllib.request.Request(
        LLAMA_CPP_RELEASES_API,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "colab-agent-ide/2.0",
        },
        method="GET",
    )
    with opener.open(req, timeout=30.0) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    releases = payload if isinstance(payload, list) else ([payload] if isinstance(payload, dict) else [])
    arch = platform.machine().lower()
    arch_token = "arm64" if "aarch64" in arch or "arm64" in arch else "x64"
    driver_cuda = _detect_driver_cuda_version()

    cuda_candidates: list[tuple[int, dict[str, object], tuple[int, int] | None, str, str]] = []
    cpu_candidates: list[tuple[int, dict[str, object], str, str]] = []

    for rel_idx, release in enumerate(releases):
        if not isinstance(release, dict):
            continue
        assets = release.get("assets") or []
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name", "")).lower()
            dl_url = str(asset.get("browser_download_url", ""))
            if not dl_url or not _is_trusted_release_url(dl_url):
                continue
            if not name.startswith("llama-"):
                continue
            if not (name.endswith(".tar.gz") or name.endswith(".tgz")):
                continue
            if "ubuntu" not in name or arch_token not in name:
                continue
            cuda_ver = _parse_asset_cuda_version(name)
            if cuda_ver is not None or "cuda" in name or "cu12" in name or "cu13" in name:
                cuda_candidates.append((rel_idx, release, cuda_ver, name, dl_url))
            else:
                cpu_candidates.append((rel_idx, release, name, dl_url))

    chosen_url: str | None = None
    cudart_url: str | None = None

    if cuda_candidates:
        if driver_cuda is not None:
            compatible = [
                cand for cand in cuda_candidates if cand[2] is not None and cand[2] <= driver_cuda
            ]
            if compatible:
                chosen = min(compatible, key=lambda c: (c[0], -c[2][0], -c[2][1]))  # type: ignore[index]
            else:
                chosen = min(
                    cuda_candidates,
                    key=lambda c: (c[2] if c[2] is not None else (999, 999), c[0]),
                )
        else:
            chosen = min(
                cuda_candidates,
                key=lambda c: (
                    c[0],
                    -(c[2][0]) if c[2] is not None else 1,
                    -(c[2][1]) if c[2] is not None else 1,
                ),
            )
        _, chosen_release, chosen_cuda_ver, _, chosen_url = chosen
        cudart_url = _find_companion_cudart_url(chosen_release, chosen_cuda_ver, arch_token)
    elif cpu_candidates:
        _, _, _, chosen_url = cpu_candidates[0]

    if not chosen_url:
        raise FileNotFoundError(
            "No compatible prebuilt Linux llama-server release archive found on GitHub."
        )
    if not _is_trusted_release_url(chosen_url):
        raise urllib.error.URLError(f"Untrusted llama-server release archive URL: {chosen_url}")
    if cudart_url and not _is_trusted_release_url(cudart_url):
        raise urllib.error.URLError(f"Untrusted cudart release archive URL: {cudart_url}")

    _log(
        f"Provisioning llama-server binary from {chosen_url} into {bin_dir}"
        + (f" (driver CUDA={driver_cuda[0]}.{driver_cuda[1]})..." if driver_cuda else "...")
    )
    with tempfile.TemporaryDirectory(prefix="llama_prov_") as tmpdir:
        archive_path = Path(tmpdir) / "llama.tar.gz"
        dl_req = urllib.request.Request(
            chosen_url,
            headers={"User-Agent": "colab-agent-ide/2.0"},
            method="GET",
        )
        with opener.open(dl_req, timeout=180.0) as resp, archive_path.open("wb") as out_f:
            shutil.copyfileobj(resp, out_f)
        _extract_release_archive(archive_path, bin_dir)

        if cudart_url:
            _log(f"Provisioning companion CUDA runtime libraries from {cudart_url} into {bin_dir}...")
            cudart_archive_path = Path(tmpdir) / "cudart.tar.gz"
            cudart_req = urllib.request.Request(
                cudart_url,
                headers={"User-Agent": "colab-agent-ide/2.0"},
                method="GET",
            )
            with opener.open(cudart_req, timeout=180.0) as resp, cudart_archive_path.open("wb") as out_f:
                shutil.copyfileobj(resp, out_f)
            _extract_release_archive(cudart_archive_path, bin_dir)

    if not target_bin.is_file() or not os.access(target_bin, os.X_OK):
        raise FileNotFoundError(
            f"Provisioned archive did not contain executable '{target_bin}'."
        )
    return str(target_bin)


def ensure_llama_server_binary(
    explicit_bin: str | None = None,
    install_dir: str | Path = DEFAULT_LLAMA_BIN_DIR,
) -> str:
    """Find ``llama-server`` or provision it into ``/content/bin/llama-server`` if absent."""
    try:
        found_bin = find_llama_server_binary(explicit_bin)
    except FileNotFoundError:
        if explicit_bin is not None:
            raise
        return provision_llama_server_binary(install_dir=install_dir)

    if explicit_bin is None and platform.system() == "Linux":
        bin_dir = Path(found_bin).parent
        ggml_cuda_files = sorted(bin_dir.glob("libggml-cuda.so*"))
        has_cudart = any(bin_dir.glob("libcudart.so*"))
        if ggml_cuda_files and not has_cudart:
            ggml_target = bin_dir / "libggml-cuda.so"
            if not ggml_target.exists():
                ggml_target = ggml_cuda_files[0]
            if _has_missing_shared_libs(
                [ggml_target, Path(found_bin)],
                env=_build_llama_subprocess_env(found_bin),
            ):
                _log(
                    f"Companion CUDA runtime libs (libcudart.so*) are missing in {bin_dir}; "
                    "re-provisioning llama-server and companion CUDA libraries..."
                )
                return provision_llama_server_binary(install_dir=bin_dir)

    return found_bin


def _build_llama_subprocess_env(resolved_bin: str) -> dict[str, str]:
    """Prepend ``Path(resolved_bin).parent`` and existing CUDA dirs to ``LD_LIBRARY_PATH``."""
    env = dict(os.environ)
    bin_dir = str(Path(resolved_bin).parent)
    existing = env.get("LD_LIBRARY_PATH", "")
    existing_parts = [p for p in existing.split(os.pathsep) if p] if existing else []

    ordered: list[str] = []
    seen: set[str] = set()

    def _add(entry: str) -> None:
        if entry and entry not in seen:
            seen.add(entry)
            ordered.append(entry)

    _add(bin_dir)
    for part in existing_parts:
        _add(part)
    for cuda_dir in ("/usr/local/cuda/compat", "/usr/local/cuda/lib64"):
        if os.path.isdir(cuda_dir):
            _add(cuda_dir)

    if ordered:
        env["LD_LIBRARY_PATH"] = os.pathsep.join(ordered)
    return env


def detect_flash_attn_args(llama_bin: str) -> list[str]:
    """Probe ``llama-server --help`` to select ``--flash-attn on`` vs legacy ``--flash-attn``."""
    try:
        proc = subprocess.run(
            [llama_bin, "--help"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=_build_llama_subprocess_env(llama_bin),
        )
        help_text = f"{proc.stdout}\n{proc.stderr}"
        if re.search(r"--flash-attn[^\n]*(?:on\|off|on,\s*off|\[on\|off|auto)", help_text, re.IGNORECASE):
            return ["--flash-attn", "on"]
    except (OSError, subprocess.SubprocessError):
        pass
    return ["--flash-attn"]


def build_llama_server_command(
    llama_bin: str,
    model_path: str | Path,
    dynamic_ctx: int,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    ngl: int = DEFAULT_NGL,
    flash_attn_args: list[str] | None = None,
    use_jinja: bool = False,
) -> list[str]:
    """Construct the ``llama-server`` invocation flags."""
    fa_args = flash_attn_args if flash_attn_args is not None else ["--flash-attn"]
    cmd = [
        llama_bin,
        "-m",
        str(model_path),
        "--host",
        host,
        "--port",
        str(port),
        "-ngl",
        str(ngl),
        "-ctk",
        "q8_0",
        "-ctv",
        "q8_0",
        *fa_args,
        "-c",
        str(dynamic_ctx),
    ]
    if use_jinja:
        cmd.append("--jinja")
    return cmd


def is_pid_alive(pid: int) -> bool:
    """Return True if an OS process with ``pid`` currently exists."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        process_query_limited_info = 0x1000
        still_active = 259
        handle = ctypes.windll.kernel32.OpenProcess(process_query_limited_info, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == still_active
            return False
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def read_pid_file(pid_file: str | Path = DEFAULT_PID_FILE) -> int | None:
    """Read integer PID from PID file if present and valid."""
    path = Path(pid_file)
    if not path.exists():
        return None
    try:
        raw = path.read_text(encoding="utf-8").strip()
        pid = int(raw)
        return pid if pid > 0 else None
    except (OSError, ValueError):
        return None


def _pid_matches_llama_server(pid: int) -> bool:
    """Verify `/proc/<pid>/cmdline` belongs to `llama-server` before signaling to avoid PID-reuse kills."""
    cmdline_path = Path(f"/proc/{pid}/cmdline")
    if not cmdline_path.exists():
        return True
    try:
        raw = cmdline_path.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="replace")
    except OSError:
        return False
    return "llama-server" in raw


def _terminate_pid_group(pid: int, force: bool = False) -> None:
    """Send SIGTERM/SIGKILL to a detached process group (POSIX) or PID (Windows)."""
    if os.name == "posix":
        if not _pid_matches_llama_server(pid):
            _log(f"Refusing to kill PID {pid}: /proc/{pid}/cmdline does not match llama-server.")
            return
        sig = signal.SIGKILL if force else signal.SIGTERM
        try:
            os.killpg(os.getpgid(pid), sig)
            return
        except (ProcessLookupError, PermissionError, OSError) as exc:
            _log(f"Process group signal fallback for PID {pid} ({exc}); signaling PID directly.")
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return
    else:
        sig = signal.SIGTERM
        try:
            os.kill(pid, sig)
        except OSError:
            return


def stop_llama_server(
    pid_file: str | Path = DEFAULT_PID_FILE,
    grace_seconds: float = DEFAULT_STOP_GRACE_SECONDS,
) -> dict[str, object]:
    """Cleanly stop a running ``llama-server`` OS process via SIGTERM -> SIGKILL."""
    pid_path = Path(pid_file)
    pid = read_pid_file(pid_path)

    if pid is None:
        if pid_path.exists():
            pid_path.unlink(missing_ok=True)
        return {"ok": True, "stopped": False, "pid": None, "message": "No running llama-server PID found."}

    if not is_pid_alive(pid):
        pid_path.unlink(missing_ok=True)
        return {
            "ok": True,
            "stopped": False,
            "pid": pid,
            "message": f"Stale PID file cleaned up (PID {pid} was not running).",
        }

    _log(f"Sending SIGTERM to llama-server PID {pid}...")
    _terminate_pid_group(pid, force=False)

    deadline = time.monotonic() + max(0.5, grace_seconds)
    while time.monotonic() < deadline:
        if not is_pid_alive(pid):
            pid_path.unlink(missing_ok=True)
            _log(f"llama-server PID {pid} exited cleanly.")
            return {"ok": True, "stopped": True, "pid": pid, "signal": "SIGTERM", "message": "Stopped cleanly."}
        time.sleep(0.25)

    _log(f"llama-server PID {pid} did not exit within {grace_seconds:.1f}s; sending SIGKILL.")
    _terminate_pid_group(pid, force=True)

    kill_deadline = time.monotonic() + 5.0
    while time.monotonic() < kill_deadline:
        if not is_pid_alive(pid):
            break
        time.sleep(0.2)

    pid_path.unlink(missing_ok=True)
    return {
        "ok": not is_pid_alive(pid),
        "stopped": True,
        "pid": pid,
        "signal": "SIGKILL",
        "message": f"Force-terminated llama-server PID {pid}.",
    }


def check_health_once(health_url: str, timeout: float = 3.0) -> tuple[bool, int, str]:
    """Perform a single HTTP GET against ``llama-server /health``."""
    req = urllib.request.Request(health_url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status_code = getattr(resp, "status", 200)
            body = resp.read().decode("utf-8", errors="replace").strip()
            if status_code == 200:
                try:
                    payload = json.loads(body) if body else {}
                    state = str(payload.get("status", "ok")).lower()
                    if state in {"ok", "healthy", "no slot available"}:
                        return True, status_code, body
                except json.JSONDecodeError:
                    return True, status_code, body
            return False, status_code, body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace").strip()
        return False, exc.code, body
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, 0, str(exc)


def _read_log_tail(log_file: Path, max_lines: int = 30, start_offset: int = 0) -> str:
    if not log_file.exists():
        return ""
    try:
        with log_file.open("rb") as fh:
            if start_offset > 0:
                fh.seek(start_offset)
            raw = fh.read()
        lines = raw.decode("utf-8", errors="replace").splitlines()
        return "\n".join(lines[-max_lines:])
    except OSError:
        return ""


def _strip_launcher_header_lines(text: str) -> str:
    """Exclude launcher-written header lines so CMD flags never trigger child error heuristics."""
    return "\n".join(
        line
        for line in text.splitlines()
        if not (line.startswith("CMD: ") or line.startswith("=== llama-server launch @ "))
    )


def wait_for_health(
    proc: subprocess.Popen[bytes] | subprocess.Popen[str],
    health_url: str,
    log_file: Path,
    timeout_seconds: float = DEFAULT_HEALTH_TIMEOUT_SECONDS,
    poll_interval_seconds: float = DEFAULT_HEALTH_POLL_INTERVAL_SECONDS,
    log_start_offset: int = 0,
) -> float:
    """Wait until ``GET /health`` reports healthy, failing fast if process crashes."""
    start_time = time.monotonic()
    deadline = start_time + timeout_seconds
    last_detail = "no response yet"

    while time.monotonic() < deadline:
        exit_code = proc.poll()
        if exit_code is not None:
            tail = _read_log_tail(log_file, start_offset=log_start_offset)
            raise RuntimeError(
                f"llama-server exited prematurely with code {exit_code} before becoming healthy.\n"
                f"--- {log_file} (tail) ---\n{tail}"
            )

        healthy, status_code, detail = check_health_once(health_url)
        if healthy:
            return round(time.monotonic() - start_time, 3)

        last_detail = f"HTTP {status_code}: {detail}" if status_code else detail
        time.sleep(poll_interval_seconds)

    tail = _read_log_tail(log_file, start_offset=log_start_offset)
    raise TimeoutError(
        f"llama-server failed to pass health check at '{health_url}' within {timeout_seconds:.0f}s "
        f"(last status: {last_detail}).\n--- {log_file} (tail) ---\n{tail}"
    )


def _is_port_available(host: str, port: int) -> bool:
    import socket

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _select_available_port(host: str, preferred_port: int) -> int:
    if _is_port_available(host, preferred_port):
        return preferred_port
    for candidate in range(18080, 18121):
        if candidate == preferred_port:
            continue
        if _is_port_available(host, candidate):
            _log(f"Port {preferred_port} is already in use; switching to free port {candidate}.")
            return candidate
    import socket

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, 0))
        chosen = int(s.getsockname()[1])
    finally:
        s.close()
    _log(f"Port {preferred_port} is already in use; switching to ephemeral free port {chosen}.")
    return chosen


def start_llama_server(
    model_path: str | Path,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    ngl: int = DEFAULT_NGL,
    cuda_overhead_gb: float = DEFAULT_CUDA_OVERHEAD_GB,
    requested_ctx: int | None = None,
    llama_bin: str | None = None,
    pid_file: str | Path = DEFAULT_PID_FILE,
    log_file: str | Path = DEFAULT_LOG_FILE,
    health_timeout_seconds: float = DEFAULT_HEALTH_TIMEOUT_SECONDS,
    gpu_index: int = 0,
) -> ServerStartResult:
    """Query live VRAM, compute safe dynamic context, spawn isolated llama-server, and verify /health."""
    resolved_model = Path(model_path).expanduser().resolve()
    if not resolved_model.is_file():
        raise FileNotFoundError(f"GGUF model file does not exist: '{resolved_model}'")

    model_size_bytes = resolved_model.stat().st_size
    if model_size_bytes <= 0:
        raise ValueError(f"GGUF model file is empty: '{resolved_model}'")
    model_weight_gb = model_size_bytes / (1024**3)

    # Stop any previous managed llama-server instance before measuring free VRAM
    pid_path = Path(pid_file)
    log_path = Path(log_file)
    existing_pid = read_pid_file(pid_path)
    if existing_pid is not None and is_pid_alive(existing_pid):
        _log(f"Stopping previous llama-server (PID {existing_pid}) to reclaim GPU VRAM...")
        stop_llama_server(pid_path)
        time.sleep(1.0)

    port = _select_available_port(host, port)

    gpu_info = query_gpu_memory(gpu_index=gpu_index)
    ctx_plan = calculate_dynamic_ctx(
        free_vram_gb=gpu_info.vram_free_gb,
        model_weight_gb=model_weight_gb,
        cuda_overhead_gb=cuda_overhead_gb,
        requested_ctx=requested_ctx,
    )

    resolved_bin = ensure_llama_server_binary(llama_bin)
    fa_args = detect_flash_attn_args(resolved_bin)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    base_url = f"http://{host}:{port}"
    health_url = f"{base_url}/health"

    popen_kwargs: dict[str, object] = {
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
        "env": _build_llama_subprocess_env(resolved_bin),
    }
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True
    else:
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

    oom_retried = False
    fa_retried = False

    try:
        while True:
            cmd = build_llama_server_command(
                llama_bin=resolved_bin,
                model_path=resolved_model,
                dynamic_ctx=ctx_plan.dynamic_ctx,
                host=host,
                port=port,
                ngl=ngl,
                flash_attn_args=fa_args,
                use_jinja=True,
            )

            _log(
                f"GPU={gpu_info.name} (free={gpu_info.vram_free_gb:.2f} GB / total={gpu_info.vram_total_gb:.2f} GB) | "
                f"model={model_weight_gb:.2f} GB | dynamic_ctx={ctx_plan.dynamic_ctx} "
                f"(est. q8_0 KV={ctx_plan.estimated_kv_cache_gb:.2f} GB)"
            )
            _log(f"Launching isolated OS process: {' '.join(cmd)}")

            with log_path.open("ab") as log_fh:
                header = (
                    f"\n=== llama-server launch @ {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} ===\n"
                    f"CMD: {' '.join(cmd)}\n"
                ).encode()
                log_fh.write(header)
                log_fh.flush()
                launch_output_offset = log_fh.tell()

                proc = subprocess.Popen(
                    cmd,
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    **popen_kwargs,
                )

            _write_text_atomic(pid_path, f"{proc.pid}\n")

            try:
                startup_seconds = wait_for_health(
                    proc=proc,
                    health_url=health_url,
                    log_file=log_path,
                    timeout_seconds=health_timeout_seconds,
                    log_start_offset=launch_output_offset,
                )
                break
            except (RuntimeError, TimeoutError) as exc:
                child_tail = _read_log_tail(log_path, start_offset=launch_output_offset)
                err_text = _strip_launcher_header_lines(f"{exc}\n{child_tail}")
                if (
                    not oom_retried
                    and _OOM_ERROR_RE.search(err_text)
                    and ctx_plan.dynamic_ctx > MIN_CONTEXT_LENGTH
                ):
                    oom_retried = True
                    stop_llama_server(pid_path, grace_seconds=5.0)
                    prev_ctx = ctx_plan.dynamic_ctx
                    retry_ctx = max(MIN_CONTEXT_LENGTH, prev_ctx // 2)
                    ctx_plan = calculate_dynamic_ctx(
                        free_vram_gb=gpu_info.vram_free_gb,
                        model_weight_gb=model_weight_gb,
                        cuda_overhead_gb=cuda_overhead_gb,
                        requested_ctx=retry_ctx,
                    )
                    _log(
                        f"OOM / VRAM allocation failure detected at ctx={prev_ctx}; "
                        f"retrying llama-server once with halved ctx={ctx_plan.dynamic_ctx} "
                        f"(est. q8_0 KV={ctx_plan.estimated_kv_cache_gb:.2f} GB)."
                    )
                    continue
                if not fa_retried and fa_args and _FLASH_ATTN_ERROR_RE.search(err_text):
                    fa_retried = True
                    stop_llama_server(pid_path, grace_seconds=5.0)
                    fa_args = []
                    _log("Flash-attention flag error detected; retrying llama-server once without --flash-attn.")
                    continue
                raise
    except Exception:
        _log("Health verification failed; cleaning up llama-server OS process.")
        stop_llama_server(pid_path, grace_seconds=5.0)
        raise

    _log(f"llama-server PID {proc.pid} is healthy at {health_url} (ready in {startup_seconds:.1f}s).")
    return ServerStartResult(
        ok=True,
        pid=proc.pid,
        model_path=str(resolved_model),
        host=host,
        port=port,
        health_url=health_url,
        base_url=base_url,
        dynamic_ctx=ctx_plan.dynamic_ctx,
        gpu_name=gpu_info.name,
        vram_total_gb=gpu_info.vram_total_gb,
        vram_free_gb=gpu_info.vram_free_gb,
        model_weight_gb=round(model_weight_gb, 3),
        estimated_kv_cache_gb=ctx_plan.estimated_kv_cache_gb,
        pid_file=str(pid_path),
        log_file=str(log_path),
        command=cmd,
        startup_seconds=startup_seconds,
    )


def get_server_status(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    pid_file: str | Path = DEFAULT_PID_FILE,
) -> dict[str, object]:
    """Inspect active llama-server PID liveness and live ``/health`` response."""
    pid = read_pid_file(pid_file)
    alive = is_pid_alive(pid) if pid is not None else False
    health_url = f"http://{host}:{port}/health"
    healthy, status_code, detail = check_health_once(health_url)
    return {
        "ok": True,
        "pid": pid,
        "process_alive": alive,
        "healthy": healthy,
        "http_status": status_code,
        "health_url": health_url,
        "detail": detail,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Launch or stop an isolated llama-server OS process with zero-OOM dynamic context.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "-m",
        "--model-path",
        default=None,
        help="Path to local GGUF model file (e.g., /content/models/model.gguf)",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"Bind host (default: {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Bind port (default: {DEFAULT_PORT})")
    parser.add_argument("-ngl", "--n-gpu-layers", type=int, default=DEFAULT_NGL, help=f"GPU layers (default: {DEFAULT_NGL})")
    parser.add_argument(
        "-c",
        "--ctx-size",
        type=int,
        default=None,
        help="Optional upper-bound context length (still clamped to real VRAM limit)",
    )
    parser.add_argument(
        "--cuda-overhead-gb",
        type=float,
        default=DEFAULT_CUDA_OVERHEAD_GB,
        help=f"Reserved CUDA workspace overhead in GB (default: {DEFAULT_CUDA_OVERHEAD_GB})",
    )
    parser.add_argument("--gpu-index", type=int, default=0, help="GPU index from nvidia-smi (default: 0)")
    parser.add_argument("--llama-bin", default=None, help="Explicit path to llama-server binary")
    parser.add_argument("--pid-file", default=DEFAULT_PID_FILE, help=f"PID file path (default: {DEFAULT_PID_FILE})")
    parser.add_argument("--log-file", default=DEFAULT_LOG_FILE, help=f"Log file path (default: {DEFAULT_LOG_FILE})")
    parser.add_argument(
        "--health-timeout",
        type=float,
        default=DEFAULT_HEALTH_TIMEOUT_SECONDS,
        help=f"Seconds to wait for /health readiness (default: {DEFAULT_HEALTH_TIMEOUT_SECONDS})",
    )
    parser.add_argument(
        "--stop",
        action="store_true",
        help="Stop the running llama-server OS process cleanly (SIGTERM -> SIGKILL)",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Check running llama-server PID and /health endpoint status",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON output to stdout",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        if args.stop:
            res = stop_llama_server(pid_file=args.pid_file)
            if args.json_output:
                sys.stdout.write(json.dumps(res, indent=2) + "\n")
            else:
                print(res["message"])
            return 0 if res["ok"] else 1

        if args.status:
            res = get_server_status(host=args.host, port=args.port, pid_file=args.pid_file)
            if args.json_output:
                sys.stdout.write(json.dumps(res, indent=2) + "\n")
            else:
                print(
                    f"pid={res['pid']} alive={res['process_alive']} "
                    f"healthy={res['healthy']} url={res['health_url']}"
                )
            return 0 if res["healthy"] else 1

        if not args.model_path:
            parser.error("--model-path is required unless --stop or --status is specified.")

        result = start_llama_server(
            model_path=args.model_path,
            host=args.host,
            port=args.port,
            ngl=args.n_gpu_layers,
            cuda_overhead_gb=args.cuda_overhead_gb,
            requested_ctx=args.ctx_size,
            llama_bin=args.llama_bin,
            pid_file=args.pid_file,
            log_file=args.log_file,
            health_timeout_seconds=args.health_timeout,
            gpu_index=args.gpu_index,
        )
    except (
        ValueError,
        RuntimeError,
        OSError,
        TimeoutError,
        urllib.error.URLError,
        subprocess.SubprocessError,
    ) as exc:
        _log(f"ERROR: {exc}")
        if args.json_output:
            sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}, indent=2) + "\n")
        return 1

    if args.json_output:
        sys.stdout.write(json.dumps(asdict(result), indent=2) + "\n")
    else:
        print(f"llama-server ready (pid={result.pid}, ctx={result.dynamic_ctx}, url={result.base_url})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
