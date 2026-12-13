from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import math
import re
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Optional
from urllib.parse import urlparse

import httpx

from app.config import Settings, get_settings
from app.schemas.runtime import (
    ColabSubscriptionResponse,
    ExternalRuntimeInfo,
    ExternalRuntimesResponse,
    GpuInfo,
    RuntimeShape,
    RuntimeSpecOption,
    RuntimeSpecsResponse,
    RuntimeVariant,
    SubscriptionTier,
    VramTier,
)
from app.services.http_client import managed_http_client

logger = logging.getLogger(__name__)

NVIDIA_SMI_QUERY_CMD = (
    "nvidia-smi --query-gpu=name,memory.total,memory.free --format=csv,noheader,nounits"
)
ACTIVITY_TIMESTAMP_PATH = "/tmp/agent_last_activity.ts"
TRUSTED_COLAB_MCP_HOST = "colaboratory.googleapis.com"
_NOTEBOOK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{3,127}$")
_ACCELERATOR_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_RUNTIME_NAME_RE = re.compile(r"^runtimes/[A-Za-z0-9._-]+$")
RUNTIME_SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "runtime_scripts"
BOOTSTRAP_SCRIPT_NAMES: tuple[str, ...] = (
    "download_model.py",
    "drive_cache.py",
    "start_llama_server.py",
    "watchdog_daemon.py",
)

# Approximate hardware specs published by Google Colab for the pre-start selector.
# Official `list_runtime_specs` does not return GB figures; real VRAM and system RAM
# are always measured via `nvidia-smi` and `/proc/meminfo` immediately after start.
COLAB_PUBLISHED_VRAM_GB: dict[str, float] = {
    "T4": 15.0,
    "L4": 22.5,
    "A100": 40.0,
    "V100": 16.0,
    "H100": 80.0,
}

COLAB_PUBLISHED_RAM_GB: dict[tuple[str, str], float] = {
    ("T4", "SHAPE_STANDARD"): 12.7,
    ("T4", "SHAPE_HIGHMEM"): 51.0,
    ("L4", "SHAPE_STANDARD"): 53.0,
    ("L4", "SHAPE_HIGHMEM"): 53.0,
    ("A100", "SHAPE_STANDARD"): 83.5,
    ("A100", "SHAPE_HIGHMEM"): 83.5,
    ("V100", "SHAPE_STANDARD"): 12.7,
    ("V100", "SHAPE_HIGHMEM"): 51.0,
}

_MEMINFO_TOTAL_RE = re.compile(r"MemTotal:\s+(\d+)\s+kB", re.IGNORECASE)
_PLACEHOLDER_SECRET_PREFIXES = (
    "change-this-",
    "replace-with-",
    "your-",
    "example-",
)


def _is_valid_watchdog_secret(secret: Optional[str]) -> bool:
    if not secret:
        return False
    cleaned = secret.strip()
    if not cleaned:
        return False
    lowered = cleaned.lower()
    return not any(lowered.startswith(prefix) for prefix in _PLACEHOLDER_SECRET_PREFIXES)


def _is_loopback_callback_url(url: str) -> bool:
    if not url or not url.strip():
        return False
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower().rstrip(".")
    return host in ("localhost", "127.0.0.1", "::1")


def _ipython_history_purge_lines(indent: str = "        ") -> list[str]:
    """Generate Python lines that clear the current cell's source from IPython In/_ih history."""
    return [
        f"{indent}try:",
        f"{indent}    _ns = globals()",
        f"{indent}    for _hk in ('In', '_ih'):",
        f"{indent}        _hv = _ns.get(_hk)",
        f"{indent}        if isinstance(_hv, list) and _hv:",
        f"{indent}            _hv[-1] = ''",
        f"{indent}    _get_ip = _ns.get('get_ipython')",
        f"{indent}    if callable(_get_ip):",
        f"{indent}        _ip = _get_ip()",
        f"{indent}        if _ip is not None:",
        f"{indent}            for _hk in ('In', '_ih'):",
        f"{indent}                _hv = getattr(_ip, 'user_ns', {{}}).get(_hk)",
        f"{indent}                if isinstance(_hv, list) and _hv:",
        f"{indent}                    _hv[-1] = ''",
        f"{indent}            _hm = getattr(_ip, 'history_manager', None)",
        f"{indent}            if _hm is not None:",
        f"{indent}                for _ha in ('input_hist_parsed', 'input_hist_raw'):",
        f"{indent}                    _hl = getattr(_hm, _ha, None)",
        f"{indent}                    if isinstance(_hl, list) and _hl:",
        f"{indent}                        _hl[-1] = ''",
        f"{indent}except Exception:",
        f"{indent}    pass",
    ]


def build_runtime_bootstrap_code(
    *,
    scripts: dict[str, bytes],
    backend_callback_url: Optional[str] = None,
    watchdog_secret: Optional[str] = None,
) -> str:
    """
    Build a single atomic Python bootstrap script for Google Colab that:
      1. Creates /content/workspace, /content/models, and /content/runtime_scripts.
      2. Decodes and atomically writes each runtime script with 0755 permissions.
      3. ALWAYS spawns watchdog_daemon.py --spawn --restart as an independent OS daemon,
         passing --backend-url and WATCHDOG_SHARED_SECRET (via a 0600 temp file into
         subprocess env, never CLI args) only when configured and non-loopback.
    """
    encoded_map = {
        name: base64.b64encode(content).decode("ascii")
        for name, content in scripts.items()
    }
    clean_callback = (backend_callback_url or "").strip().rstrip("/")
    attach_remote_callback = bool(
        clean_callback
        and not _is_loopback_callback_url(clean_callback)
        and _is_valid_watchdog_secret(watchdog_secret)
    )
    secret_b64 = (
        base64.b64encode(watchdog_secret.strip().encode("utf-8")).decode("ascii")
        if attach_remote_callback and watchdog_secret is not None
        else ""
    )

    lines = [
        "def _colab_bootstrap_runtime():",
        "    import base64, os, subprocess, sys, tempfile",
        "    for _d in ('/content/workspace', '/content/models', '/content/runtime_scripts'):",
        "        os.makedirs(_d, exist_ok=True)",
        f"    _SCRIPTS_B64 = {encoded_map!r}",
        "    for _name, _b64 in _SCRIPTS_B64.items():",
        "        _dst = os.path.join('/content/runtime_scripts', _name)",
        "        _tmp = _dst + '.tmp'",
        "        with open(_tmp, 'wb') as _f:",
        "            _f.write(base64.b64decode(_b64.encode('ascii')))",
        "        os.chmod(_tmp, 0o755)",
        "        os.replace(_tmp, _dst)",
    ]

    if attach_remote_callback and secret_b64:
        lines.extend(
            [
                f"    _secret_b64 = {secret_b64!r}",
                "    _secret_path = None",
                "    _wd_env = dict(os.environ)",
                "    try:",
                "        _fd, _secret_path = tempfile.mkstemp(prefix='.wd_sec_')",
                "        os.chmod(_secret_path, 0o600)",
                "        with os.fdopen(_fd, 'wb') as _sf:",
                "            _sf.write(base64.b64decode(_secret_b64.encode('ascii')))",
                "        with open(_secret_path, 'r', encoding='utf-8') as _rf:",
                "            _wd_env['WATCHDOG_SHARED_SECRET'] = _rf.read()",
                f"        _wd_env['COLAB_AGENT_BACKEND_URL'] = {clean_callback!r}",
                "        _wd_proc = subprocess.run(",
                "            [",
                "                sys.executable,",
                "                '/content/runtime_scripts/watchdog_daemon.py',",
                "                '--spawn',",
                "                '--restart',",
                f"                '--backend-url', {clean_callback!r},",
                "                '--json',",
                "            ],",
                "            env=_wd_env,",
                "            capture_output=True,",
                "            text=True,",
                "        )",
                "        if _wd_proc.stdout: sys.stdout.write(_wd_proc.stdout)",
                "        if _wd_proc.stderr: sys.stderr.write(_wd_proc.stderr)",
                "        if _wd_proc.returncode != 0: raise SystemExit(_wd_proc.returncode)",
                "    finally:",
                "        _wd_env.pop('WATCHDOG_SHARED_SECRET', None)",
                "        del _wd_env, _secret_b64",
                "        if _secret_path and os.path.exists(_secret_path):",
                "            os.unlink(_secret_path)",
                *_ipython_history_purge_lines("        "),
            ]
        )
    else:
        lines.extend(
            [
                "    _wd_proc = subprocess.run(",
                "        [",
                "            sys.executable,",
                "            '/content/runtime_scripts/watchdog_daemon.py',",
                "            '--spawn',",
                "            '--restart',",
                "            '--json',",
                "        ],",
                "        capture_output=True,",
                "        text=True,",
                "    )",
                "    if _wd_proc.stdout: sys.stdout.write(_wd_proc.stdout)",
                "    if _wd_proc.stderr: sys.stderr.write(_wd_proc.stderr)",
                "    if _wd_proc.returncode != 0: raise SystemExit(_wd_proc.returncode)",
            ]
        )

    lines.extend(
        [
            "try:",
            "    _colab_bootstrap_runtime()",
            "finally:",
            "    del _colab_bootstrap_runtime",
        ]
    )
    return "\n".join(lines) + "\n"


def _is_ip_literal(hostname: str) -> bool:
    cleaned = hostname.strip("[]")
    try:
        ipaddress.ip_address(cleaned)
        return True
    except ValueError:
        return False


def _parse_strict_https_endpoint(url: str) -> tuple[str, str, int, str]:
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() != "https":
        raise ValueError(f"Colab MCP endpoint must use https:// scheme: {url!r}")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError(f"Userinfo ('@') is forbidden in Colab MCP endpoint: {url!r}")
    if parsed.query or parsed.fragment:
        raise ValueError(f"Query strings and fragments are forbidden in Colab MCP endpoint: {url!r}")
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        raise ValueError(f"Missing hostname in Colab MCP endpoint: {url!r}")
    if (
        hostname == "localhost"
        or hostname.endswith(".local")
        or hostname.endswith(".internal")
        or _is_ip_literal(hostname)
    ):
        raise ValueError(
            f"Loopback, private, link-local, or IP literal endpoints are forbidden: {url!r}"
        )
    try:
        port = parsed.port or 443
    except ValueError as exc:
        raise ValueError(f"Invalid port in Colab MCP endpoint: {url!r}") from exc
    path = parsed.path.rstrip("/") or "/"
    return ("https", hostname, port, path)


def validate_mcp_endpoint(
    endpoint: Optional[str],
    configured_mcp_url: str,
) -> str:
    """
    Prevent SSRF & Bearer token exfiltration by enforcing a strict HTTPS allowlist
    for Colab MCP endpoints (official colaboratory.googleapis.com/mcp or configured origin/path).
    """
    allowed_origins: set[tuple[str, str, int]] = {("https", TRUSTED_COLAB_MCP_HOST, 443)}
    allowed_paths: set[str] = {"/mcp"}
    if configured_mcp_url and configured_mcp_url.strip():
        try:
            cfg_scheme, cfg_host, cfg_port, cfg_path = _parse_strict_https_endpoint(
                configured_mcp_url
            )
            allowed_origins.add((cfg_scheme, cfg_host, cfg_port))
            if cfg_path != "/":
                allowed_paths.add(cfg_path)
        except ValueError as exc:
            raise ValueError(f"Configured COLAB_MCP_URL is invalid: {exc}") from exc

    candidate = (endpoint or configured_mcp_url).strip()
    if not candidate:
        raise ValueError("Colab MCP endpoint cannot be empty.")

    scheme, host, port, path = _parse_strict_https_endpoint(candidate)
    if (scheme, host, port) not in allowed_origins:
        raise ValueError(
            f"Untrusted Colab runtime_endpoint origin '{host}'. "
            f"Only '{TRUSTED_COLAB_MCP_HOST}' or configured COLAB_MCP_URL is permitted."
        )
    if path not in allowed_paths:
        raise ValueError(
            f"Untrusted Colab runtime_endpoint path '{path}'. Only '/mcp' is permitted."
        )
    return candidate


def validate_notebook_id(notebook_id: Optional[str]) -> Optional[str]:
    """Validate Drive notebook_id format and block leading '-' CLI option injection."""
    if notebook_id is None:
        return None
    cleaned = notebook_id.strip()
    if not cleaned:
        return None
    if not _NOTEBOOK_ID_RE.match(cleaned):
        raise ValueError(
            "Invalid notebook_id format. Expected 4-128 alphanumeric, '_' or '-' characters "
            "starting with an alphanumeric character."
        )
    return cleaned


def validate_accelerator(accelerator: Optional[str]) -> Optional[str]:
    """Validate requested Colab GPU accelerator identifier (e.g., T4, L4, A100, H100)."""
    if accelerator is None:
        return None
    cleaned = accelerator.strip()
    if not cleaned:
        return None
    if not _ACCELERATOR_RE.match(cleaned):
        raise ValueError(
            f"Invalid accelerator identifier {accelerator!r}. "
            "Expected 1-32 alphanumeric, '_' or '-' characters."
        )
    return cleaned.upper()


def validate_runtime_name(runtime_name: str) -> str:
    """Validate Colab runtime resource name format (`runtimes/<id>`)."""
    if not isinstance(runtime_name, str):
        raise ValueError("Invalid Colab runtime resource name: expected string.")
    cleaned = runtime_name.strip()
    if not _RUNTIME_NAME_RE.match(cleaned) or cleaned in ("runtimes/.", "runtimes/.."):
        raise ValueError(
            f"Invalid Colab runtime resource name {runtime_name!r}. "
            "Expected 'runtimes/<id>' matching ^runtimes/[A-Za-z0-9._-]+$."
        )
    return cleaned


class ColabBridgeError(RuntimeError):
    """Raised when both official Colab API/MCP and local colab CLI execution fail."""


ColabUnavailableReason = Literal[
    "FAILED_PRECONDITION",
    "RESOURCE_EXHAUSTED",
    "DEADLINE_EXCEEDED",
    "UNAUTHENTICATED",
    "PERMISSION_DENIED",
]


class ColabRuntimeUnavailableError(ColabBridgeError):
    """Typed exception for structured Colab MCP provisioning errors."""

    def __init__(
        self,
        *,
        reason: ColabUnavailableReason,
        status_code: int,
        user_message: str,
        tried_specs: Optional[list[str]] = None,
        raw_error: str = "",
    ) -> None:
        super().__init__(user_message)
        self.reason: ColabUnavailableReason = reason
        self.status_code: int = status_code
        self.tried_specs: list[str] = list(tried_specs or [])
        self.user_message: str = user_message
        self.raw_error: str = raw_error


def _classify_mcp_error_reason(exc: Exception) -> Optional[ColabUnavailableReason]:
    text = str(exc).lower()
    if "precondition check failed" in text or "failed_precondition" in text:
        return "FAILED_PRECONDITION"
    if "resource_exhausted" in text or "rate limit" in text or "http 429" in text:
        return "RESOURCE_EXHAUSTED"
    if "deadline_exceeded" in text or "timed out" in text:
        return "DEADLINE_EXCEEDED"
    if "unauthenticated" in text or "http 401" in text:
        return "UNAUTHENTICATED"
    if "permission_denied" in text or "http 403" in text:
        return "PERMISSION_DENIED"
    return None


@dataclass
class ColabExecutionResult:
    status: Literal["ok", "error", "timeout", "cancelled"]
    stdout: str = ""
    stderr: str = ""
    exit_code: int = 0
    duration_ms: int = 0
    timed_out: bool = False


@dataclass
class ColabRuntimeStartResult:
    runtime_session_id: str
    gpu: Optional[GpuInfo]
    endpoint: str
    system_ram_total_gb: Optional[float] = None
    provisioned_accelerator: Optional[str] = None
    provisioned_shape: Optional[RuntimeShape] = None
    fallback_notice: Optional[str] = None


def parse_meminfo_total_gb(raw: str) -> Optional[float]:
    """Parse Linux /proc/meminfo MemTotal (kB) into GiB rounded to 2 decimals."""
    if not raw:
        return None
    match = _MEMINFO_TOTAL_RE.search(raw)
    if not match:
        return None
    kb = int(match.group(1))
    if kb <= 0:
        return None
    return round(kb / 1024.0 / 1024.0, 2)


def classify_vram_tier(vram_total_gb: float) -> VramTier:
    """Derive VRAM hardware tier strictly from real nvidia-smi memory.total."""
    if vram_total_gb >= 72.0:
        return "80GB_CLASS"
    if vram_total_gb >= 36.0:
        return "40GB_CLASS"
    if vram_total_gb >= 20.0:
        return "24GB_CLASS"
    if vram_total_gb >= 14.0:
        return "16GB_CLASS"
    return "OTHER"


def parse_nvidia_smi_output(raw: str) -> GpuInfo:
    """
    Parse real output from:
      nvidia-smi --query-gpu=name,memory.total,memory.free --format=csv,noheader,nounits
    Example:
      'NVIDIA L4, 23034, 22450'
    """
    if not raw or not raw.strip():
        raise ValueError("Empty nvidia-smi output; no GPU detected.")

    first_line = next((line.strip() for line in raw.splitlines() if line.strip()), "")
    parts = [part.strip() for part in first_line.split(",")]
    if len(parts) < 3:
        raise ValueError(
            f"Unexpected nvidia-smi CSV format (expected 3 comma-separated fields): {first_line!r}"
        )

    gpu_name = parts[0]
    if not gpu_name:
        raise ValueError("GPU name missing in nvidia-smi output.")

    try:
        total_mb = int(round(float(parts[1])))
        free_mb = int(round(float(parts[2])))
    except ValueError as exc:
        raise ValueError(f"Non-numeric VRAM values in nvidia-smi output: {first_line!r}") from exc

    if total_mb <= 0 or free_mb < 0:
        raise ValueError(f"Invalid VRAM numbers in nvidia-smi output: {first_line!r}")

    total_gb = round(total_mb / 1024.0, 2)
    free_gb = round(min(free_mb, total_mb) / 1024.0, 2)
    used_gb = round(max(0.0, total_gb - free_gb), 2)

    return GpuInfo(
        name=gpu_name,
        vram_total_mb=total_mb,
        vram_free_mb=min(free_mb, total_mb),
        vram_total_gb=total_gb,
        vram_free_gb=free_gb,
        vram_used_gb=used_gb,
        vram_tier=classify_vram_tier(total_gb),
    )


def _parse_mcp_http_response(resp: httpx.Response) -> dict[str, Any]:
    """
    Parse Google Colab MCP HTTP response supporting both `application/json`
    and `text/event-stream` (SSE frames with `data: {...}` JSON-RPC envelopes).
    """
    content_type = resp.headers.get("content-type", "").lower()
    raw_text = resp.text

    if "text/event-stream" in content_type or raw_text.lstrip().startswith(("event:", "data:")):
        parsed_events: list[dict[str, Any]] = []
        data_lines: list[str] = []

        def _flush_frame() -> None:
            if not data_lines:
                return
            payload_str = "\n".join(data_lines).strip()
            data_lines.clear()
            if not payload_str or payload_str == "[DONE]":
                return
            try:
                obj = json.loads(payload_str)
                if isinstance(obj, dict):
                    parsed_events.append(obj)
            except json.JSONDecodeError:
                logger.debug("Skipping non-JSON SSE data frame from Colab MCP")

        for line in raw_text.splitlines():
            stripped = line.strip()
            if not stripped:
                _flush_frame()
                continue
            if stripped.startswith("data:"):
                data_lines.append(stripped[5:].strip())
        _flush_frame()

        if not parsed_events:
            raise ColabBridgeError("Colab MCP SSE response contained no JSON-RPC payload.")

        for candidate in reversed(parsed_events):
            if "result" in candidate or "error" in candidate:
                return candidate
        return parsed_events[-1]

    body = resp.json()
    if not isinstance(body, dict):
        raise ColabBridgeError("Colab MCP endpoint returned a non-object JSON payload.")
    return body


def _extract_mcp_text_payload(rpc_body: dict[str, Any]) -> dict[str, Any]:
    """Normalize MCP JSON-RPC 2.0 tool result payloads."""
    if "error" in rpc_body and rpc_body["error"]:
        err = rpc_body["error"]
        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
        raise ColabBridgeError(f"Colab MCP JSON-RPC error: {msg}")

    result = rpc_body.get("result")
    if isinstance(result, dict):
        if result.get("isError"):
            content = result.get("content")
            err_text = ""
            if isinstance(content, list):
                err_text = "\n".join(
                    str(item.get("text", ""))
                    for item in content
                    if isinstance(item, dict) and item.get("text")
                )
            raise ColabBridgeError(f"Colab MCP tool returned error: {err_text or result}")
        if "structuredContent" in result and isinstance(result["structuredContent"], dict):
            return result["structuredContent"]
        content = result.get("content")
        if isinstance(content, list) and content:
            text_parts = [
                item.get("text", "")
                for item in content
                if isinstance(item, dict) and item.get("type") == "text"
            ]
            joined = "\n".join(part for part in text_parts if part)
            if joined:
                try:
                    parsed = json.loads(joined)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    return {"stdout": joined, "exit_code": 0}
        return result
    return {}


DEFAULT_GPU_RUNTIME_SPEC: dict[str, str] = {
    "variant": "VARIANT_GPU",
    "accelerator": "T4",
    "shape": "SHAPE_STANDARD",
}
_PREFERRED_ACCELERATORS: tuple[str, ...] = ("L4", "T4", "A100")


def _normalize_variant(raw: Any) -> RuntimeVariant:
    val = str(raw or "").upper()
    if val in ("VARIANT_GPU", "VARIANT_CPU", "VARIANT_TPU", "VARIANT_UNSPECIFIED"):
        return val  # type: ignore[return-value]
    return "VARIANT_UNSPECIFIED"


def _normalize_shape(raw: Any) -> RuntimeShape:
    val = str(raw or "").upper()
    if val in ("SHAPE_STANDARD", "SHAPE_HIGHMEM", "SHAPE_UNSPECIFIED"):
        return val  # type: ignore[return-value]
    return "SHAPE_STANDARD"


def _shape_display_label(shape: RuntimeShape) -> str:
    if shape == "SHAPE_HIGHMEM":
        return "High-RAM"
    if shape == "SHAPE_STANDARD":
        return "Standard"
    return "Default"


def _format_gb_compact(val: float) -> str:
    return f"{val:.1f}".rstrip("0").rstrip(".")


def _lookup_published_hardware(
    variant: RuntimeVariant,
    accelerator: str,
    shape: RuntimeShape,
) -> tuple[Optional[float], Optional[float]]:
    if variant != "VARIANT_GPU":
        return (None, None)
    acc = accelerator.upper()
    vram_gb = COLAB_PUBLISHED_VRAM_GB.get(acc)
    ram_gb = COLAB_PUBLISHED_RAM_GB.get((acc, shape))
    return (vram_gb, ram_gb)


def parse_runtime_specs_response(specs_payload: dict[str, Any]) -> RuntimeSpecsResponse:
    """Parse official Colab MCP `list_runtime_specs` output into UI-ready options."""
    raw_specs = specs_payload.get("runtimeSpecs") or specs_payload.get("runtime_specs") or []
    options: list[RuntimeSpecOption] = []

    if isinstance(raw_specs, list):
        for item in raw_specs:
            if not isinstance(item, dict):
                continue
            key = item.get("key") if isinstance(item.get("key"), dict) else item
            variant = _normalize_variant(key.get("variant"))
            shape = _normalize_shape(key.get("shape"))
            eligible = item.get("eligible") is not False
            raw_acc = str(key.get("accelerator") or "NONE").strip()
            acc = raw_acc.upper() if raw_acc else "NONE"
            shape_label = _shape_display_label(shape)
            expected_vram_gb, expected_ram_gb = _lookup_published_hardware(variant, acc, shape)

            if variant == "VARIANT_GPU":
                base_label = f"NVIDIA {acc} · {shape_label}"
            elif variant == "VARIANT_TPU":
                base_label = f"TPU {acc} · {shape_label}"
            else:
                base_label = f"CPU · {shape_label}"

            hw_parts: list[str] = []
            if expected_vram_gb is not None:
                hw_parts.append(f"VRAM ~{_format_gb_compact(expected_vram_gb)} GB")
            if expected_ram_gb is not None:
                hw_parts.append(f"RAM ~{_format_gb_compact(expected_ram_gb)} GB")
            label = f"{base_label} ({' · '.join(hw_parts)})" if hw_parts else base_label

            options.append(
                RuntimeSpecOption(
                    variant=variant,
                    accelerator=acc,
                    shape=shape,
                    eligible=eligible,
                    expected_vram_gb=expected_vram_gb,
                    expected_ram_gb=expected_ram_gb,
                    label=label,
                )
            )

    # Sort GPU options first, then eligible first, then preferred accelerator order
    def _sort_key(opt: RuntimeSpecOption) -> tuple[int, int, int, int]:
        variant_rank = 0 if opt.variant == "VARIANT_GPU" else (1 if opt.variant == "VARIANT_TPU" else 2)
        eligible_rank = 0 if opt.eligible else 1
        acc_rank = len(_PREFERRED_ACCELERATORS)
        for idx, pref in enumerate(_PREFERRED_ACCELERATORS):
            if opt.accelerator == pref or pref in opt.accelerator:
                acc_rank = idx
                break
        shape_rank = 0 if opt.shape == "SHAPE_STANDARD" else 1
        return (variant_rank, eligible_rank, acc_rank, shape_rank)

    options.sort(key=_sort_key)

    gpu_eligible = [opt for opt in options if opt.variant == "VARIANT_GPU" and opt.eligible]
    default_acc: Optional[str] = None
    default_shape: Optional[RuntimeShape] = None
    if gpu_eligible:
        default_acc = gpu_eligible[0].accelerator
        default_shape = gpu_eligible[0].shape

    return RuntimeSpecsResponse(
        specs=options,
        default_accelerator=default_acc,
        default_shape=default_shape,
    )


def _select_gpu_runtime_spec(specs_payload: dict[str, Any]) -> dict[str, Any]:
    """Select the highest-priority eligible VARIANT_GPU spec from `list_runtime_specs`."""
    parsed = parse_runtime_specs_response(specs_payload)
    for opt in parsed.specs:
        if opt.variant == "VARIANT_GPU" and opt.eligible:
            return {
                "variant": "VARIANT_GPU",
                "accelerator": opt.accelerator,
                "shape": opt.shape,
            }
    return dict(DEFAULT_GPU_RUNTIME_SPEC)


_SUBSCRIPTION_TIER_MAP: dict[str, tuple[SubscriptionTier, str]] = {
    "SUBSCRIPTION_TIER_FREE": ("FREE", "Free"),
    "SUBSCRIPTION_TIER_PRO": ("PRO", "Pro"),
    "SUBSCRIPTION_TIER_PRO_PLUS": ("PRO_PLUS", "Pro+"),
}


def parse_subscription_response(payload: dict[str, Any]) -> ColabSubscriptionResponse:
    """Parse official Colab MCP `get_subscription` output without fabricating tier or compute units."""
    if not isinstance(payload, dict):
        return ColabSubscriptionResponse()

    source = payload
    nested = payload.get("subscription")
    if isinstance(nested, dict):
        if (
            "subscriptionTier" not in payload
            and "subscription_tier" not in payload
            and "tier" not in payload
        ):
            source = nested

    raw_tier_val = (
        source.get("subscriptionTier")
        or source.get("subscription_tier")
        or source.get("tier")
    )
    raw_tier: Optional[str] = None
    if isinstance(raw_tier_val, str) and raw_tier_val.strip():
        raw_tier = raw_tier_val.strip()

    tier: SubscriptionTier = "UNKNOWN"
    label = "Bilinmiyor"
    if raw_tier:
        mapped = _SUBSCRIPTION_TIER_MAP.get(raw_tier.upper())
        if mapped is not None:
            tier, label = mapped

    raw_balance = source.get("paidComputeUnitsBalance")
    if raw_balance is None:
        raw_balance = source.get("paid_compute_units_balance")
    if raw_balance is None and isinstance(nested, dict) and source is not nested:
        raw_balance = nested.get("paidComputeUnitsBalance")
        if raw_balance is None:
            raw_balance = nested.get("paid_compute_units_balance")

    balance: Optional[float] = None
    if raw_balance is not None and not isinstance(raw_balance, bool):
        try:
            parsed_balance = float(raw_balance)
            if math.isfinite(parsed_balance) and parsed_balance >= 0.0:
                balance = parsed_balance
        except (TypeError, ValueError):
            balance = None

    return ColabSubscriptionResponse(
        tier=tier,
        label=label,
        raw_tier=raw_tier,
        paid_compute_units_balance=balance,
    )


def _format_execution_error(exec_error: Any) -> str:
    if not isinstance(exec_error, dict):
        return str(exec_error)
    name = str(exec_error.get("name", "ExecutionError"))
    value = str(exec_error.get("value", ""))
    traceback_raw = exec_error.get("traceback")
    if isinstance(traceback_raw, list) and traceback_raw:
        return "\n".join(str(line) for line in traceback_raw)
    if isinstance(traceback_raw, str) and traceback_raw.strip():
        return traceback_raw
    return f"{name}: {value}" if value else name


class ColabBridge:
    """
    Execution bridge for Google Colab GPU runtimes.
    Uses the official Colab API / MCP endpoint (https://colaboratory.googleapis.com/mcp)
    with fallback to the locally installed `colab` CLI. Never uses Drive API for execution.
    """

    def __init__(
        self,
        settings: Optional[Settings] = None,
        http_client: Optional[httpx.AsyncClient] = None,
        sleep_fn: Optional[Callable[[float], Awaitable[None]]] = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._http_client = http_client
        self._sleep_fn: Callable[[float], Awaitable[None]] = sleep_fn or asyncio.sleep

    def _validate_mcp_endpoint(self, endpoint: Optional[str]) -> str:
        return validate_mcp_endpoint(endpoint, self._settings.colab_mcp_url)

    async def _call_mcp_tool(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        access_token: str,
        endpoint: Optional[str] = None,
        timeout_seconds: float = 60.0,
    ) -> dict[str, Any]:
        target_url = self._validate_mcp_endpoint(endpoint)
        auth_token = (access_token or "").strip() or self._settings.colab_auth_token.strip()
        if not auth_token:
            raise ColabBridgeError("Missing Colab OAuth access token.")
        headers = {
            "Authorization": f"Bearer {auth_token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        payload = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": "tools/call",
            "params": {
                "name": tool_name,
                "arguments": arguments,
            },
        }
        max_429_retries = 2
        resp: Optional[httpx.Response] = None
        async with managed_http_client(self._http_client, timeout=timeout_seconds) as client:
            for attempt in range(max_429_retries + 1):
                resp = await client.post(target_url, headers=headers, json=payload)
                if resp.status_code != 429:
                    break
                if attempt < max_429_retries:
                    retry_after_raw = resp.headers.get("Retry-After")
                    delay = 3.0 * (2**attempt)
                    if retry_after_raw is not None:
                        try:
                            parsed_delay = float(retry_after_raw.strip())
                            if math.isfinite(parsed_delay):
                                delay = max(1.0, min(15.0, parsed_delay))
                        except ValueError:
                            pass
                    logger.warning(
                        "Colab MCP returned HTTP 429 for %s (attempt %s/%s); retrying in %.1fs",
                        tool_name,
                        attempt + 1,
                        max_429_retries + 1,
                        delay,
                    )
                    await self._sleep_fn(delay)

        assert resp is not None
        if resp.status_code == 429:
            raise ColabBridgeError(
                "Google Colab dakikalık istek sınırına (HTTP 429) ulaşıldı; "
                f"birkaç saniye bekleyip tekrar deneyin. Detay: {resp.text[:300]}"
            )
        if resp.status_code >= 400:
            raise ColabBridgeError(
                f"Colab MCP endpoint {target_url} returned HTTP {resp.status_code}: {resp.text[:300]}"
            )

        body = _parse_mcp_http_response(resp)
        return _extract_mcp_text_payload(body)

    async def _run_colab_cli(
        self,
        args: list[str],
        *,
        timeout_seconds: float = 60.0,
    ) -> ColabExecutionResult:
        cli_bin = shutil.which(self._settings.colab_cli_bin)
        if not cli_bin:
            raise ColabBridgeError(
                f"Local Colab CLI '{self._settings.colab_cli_bin}' is not installed in PATH."
            )

        started = time.perf_counter()
        proc = await asyncio.create_subprocess_exec(
            cli_bin,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(),
                timeout=timeout_seconds,
            )
        except asyncio.TimeoutError:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            elapsed = int((time.perf_counter() - started) * 1000)
            return ColabExecutionResult(
                status="timeout",
                stdout="",
                stderr=f"Colab CLI execution timed out after {int(timeout_seconds)} seconds.",
                exit_code=-1,
                duration_ms=elapsed,
                timed_out=True,
            )
        except BaseException:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise

        elapsed = int((time.perf_counter() - started) * 1000)
        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        stderr_text = stderr_bytes.decode("utf-8", errors="replace")
        exit_code = proc.returncode if proc.returncode is not None else 1
        return ColabExecutionResult(
            status="ok" if exit_code == 0 else "error",
            stdout=stdout_text,
            stderr=stderr_text,
            exit_code=exit_code,
            duration_ms=elapsed,
            timed_out=False,
        )

    async def list_runtime_specs(
        self,
        *,
        access_token: str,
        runtime_endpoint: Optional[str] = None,
    ) -> RuntimeSpecsResponse:
        """Query eligible GPU/High-RAM specs from official Colab MCP `list_runtime_specs`."""
        endpoint = self._validate_mcp_endpoint(runtime_endpoint)
        specs_payload = await self._call_mcp_tool(
            tool_name="list_runtime_specs",
            arguments={},
            access_token=access_token,
            endpoint=endpoint,
            timeout_seconds=30.0,
        )
        return parse_runtime_specs_response(specs_payload)

    async def get_subscription(
        self,
        *,
        access_token: str,
        runtime_endpoint: Optional[str] = None,
    ) -> ColabSubscriptionResponse:
        """Query Colab subscription tier and balance via official Colab MCP `get_subscription`."""
        endpoint = self._validate_mcp_endpoint(runtime_endpoint)
        payload = await self._call_mcp_tool(
            tool_name="get_subscription",
            arguments={},
            access_token=access_token,
            endpoint=endpoint,
            timeout_seconds=30.0,
        )
        return parse_subscription_response(payload)

    async def list_active_runtimes(
        self,
        *,
        access_token: str,
        runtime_endpoint: Optional[str] = None,
        current_runtime_session_id: Optional[str] = None,
    ) -> ExternalRuntimesResponse:
        """List active Colab runtimes and identify which ones are external to the current session."""
        endpoint = self._validate_mcp_endpoint(runtime_endpoint)
        listed = await self._call_mcp_tool(
            tool_name="list_runtimes",
            arguments={},
            access_token=access_token,
            endpoint=endpoint,
            timeout_seconds=30.0,
        )
        managed_runtime_name: Optional[str] = None
        if current_runtime_session_id and isinstance(current_runtime_session_id, str):
            candidate = current_runtime_session_id.strip().split("/sessions/")[0]
            if candidate:
                managed_runtime_name = (
                    candidate if candidate.startswith("runtimes/") else f"runtimes/{candidate}"
                )

        runtimes: list[ExternalRuntimeInfo] = []
        raw_runtimes = listed.get("runtimes") or []
        if isinstance(raw_runtimes, list):
            for rt in raw_runtimes:
                if not isinstance(rt, dict) or not rt.get("name"):
                    continue
                name = str(rt["name"]).strip()
                if not name:
                    continue
                spec = rt.get("runtimeSpec") or rt.get("runtime_spec") or {}
                if not isinstance(spec, dict):
                    spec = {}
                variant = _normalize_variant(spec.get("variant"))
                raw_acc = str(spec.get("accelerator") or "NONE").strip()
                acc = raw_acc.upper() if raw_acc else "NONE"
                shape = _normalize_shape(spec.get("shape", "SHAPE_STANDARD"))
                shape_label = _shape_display_label(shape)
                if variant == "VARIANT_GPU":
                    label = (
                        f"NVIDIA {acc} · {shape_label}"
                        if acc != "NONE"
                        else f"GPU · {shape_label}"
                    )
                elif variant == "VARIANT_TPU":
                    label = f"TPU {acc} · {shape_label}"
                elif variant == "VARIANT_CPU":
                    label = f"CPU · {shape_label}"
                else:
                    label = f"CPU · {shape_label}" if acc == "NONE" else f"{acc} · {shape_label}"

                runtimes.append(
                    ExternalRuntimeInfo(
                        name=name,
                        variant=variant,
                        accelerator=acc,
                        shape=shape,
                        label=label,
                        managed_by_app=bool(managed_runtime_name and name == managed_runtime_name),
                    )
                )

        external_count = sum(1 for rt in runtimes if not rt.managed_by_app)
        return ExternalRuntimesResponse(runtimes=runtimes, external_count=external_count)

    async def delete_runtime_by_name(
        self,
        *,
        access_token: str,
        runtime_name: str,
        runtime_endpoint: Optional[str] = None,
    ) -> None:
        """Delete a Colab runtime by validated resource name (`runtimes/<id>`)."""
        safe_name = validate_runtime_name(runtime_name)
        endpoint = self._validate_mcp_endpoint(runtime_endpoint)
        await self._call_mcp_tool(
            tool_name="delete_runtime",
            arguments={"name": safe_name, "allowMissing": True},
            access_token=access_token,
            endpoint=endpoint,
            timeout_seconds=20.0,
        )

    async def _create_runtime_with_retries(
        self,
        *,
        spec: dict[str, Any],
        access_token: str,
        endpoint: str,
    ) -> dict[str, Any]:
        """
        Call Colab MCP `create_runtime` handling DEADLINE_EXCEEDED (reuse same requestId)
        and RESOURCE_EXHAUSTED (exponential backoff: 2s, 4s, 8s).
        """
        request_id = str(uuid.uuid4())
        max_attempts = 3
        last_exc: Optional[Exception] = None

        for attempt in range(1, max_attempts + 1):
            try:
                return await self._call_mcp_tool(
                    tool_name="create_runtime",
                    arguments={
                        "requestId": request_id,
                        "runtime": {"runtimeSpec": spec},
                    },
                    access_token=access_token,
                    endpoint=endpoint,
                    timeout_seconds=120.0,
                )
            except Exception as exc:
                last_exc = exc
                reason = _classify_mcp_error_reason(exc)
                if reason == "DEADLINE_EXCEEDED" and attempt < max_attempts:
                    # Per Colab MCP spec: repeating the identical requestId awaits the in-flight runtime
                    continue
                if reason == "RESOURCE_EXHAUSTED" and attempt < max_attempts:
                    await self._sleep_fn(float(2**attempt))
                    continue
                raise

        assert last_exc is not None
        raise last_exc

    @staticmethod
    def _build_candidate_runtime_specs(
        *,
        specs_payload: Optional[dict[str, Any]],
        requested_accelerator: Optional[str],
        requested_shape: Optional[RuntimeShape],
        requested_variant: Optional[RuntimeVariant] = None,
    ) -> list[dict[str, Any]]:
        effective_variant: Optional[RuntimeVariant] = (
            None
            if requested_variant in (None, "VARIANT_UNSPECIFIED")
            else requested_variant
        )
        norm_acc = requested_accelerator.upper() if requested_accelerator else None

        if effective_variant == "VARIANT_CPU":
            if norm_acc and norm_acc != "NONE":
                raise ValueError("Cannot specify a GPU accelerator when variant is VARIANT_CPU.")
            return [
                {
                    "variant": "VARIANT_CPU",
                    "shape": requested_shape or "SHAPE_STANDARD",
                }
            ]

        if norm_acc == "NONE":
            return [
                {
                    "variant": "VARIANT_CPU",
                    "shape": requested_shape or "SHAPE_STANDARD",
                }
            ]

        if norm_acc:
            target_variant: RuntimeVariant = effective_variant or "VARIANT_GPU"
            return [
                {
                    "variant": target_variant,
                    "accelerator": norm_acc,
                    "shape": requested_shape or "SHAPE_STANDARD",
                }
            ]

        if effective_variant is not None:
            if effective_variant == "VARIANT_GPU":
                selected = (
                    _select_gpu_runtime_spec(specs_payload)
                    if specs_payload
                    else dict(DEFAULT_GPU_RUNTIME_SPEC)
                )
                if requested_shape:
                    selected["shape"] = requested_shape
                return [selected]
            return [
                {
                    "variant": effective_variant,
                    "shape": requested_shape or "SHAPE_STANDARD",
                }
            ]

        candidates: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()

        def _add(acc: str, shp: RuntimeShape) -> None:
            key = (acc.upper(), shp)
            if key not in seen:
                seen.add(key)
                candidates.append(
                    {
                        "variant": "VARIANT_GPU",
                        "accelerator": acc.upper(),
                        "shape": shp,
                    }
                )

        if specs_payload:
            parsed = parse_runtime_specs_response(specs_payload)
            for opt in parsed.specs:
                if opt.variant == "VARIANT_GPU" and opt.eligible:
                    _add(opt.accelerator, requested_shape or opt.shape)

        if not candidates:
            fallback_shape: RuntimeShape = requested_shape or "SHAPE_STANDARD"
            _add(DEFAULT_GPU_RUNTIME_SPEC["accelerator"], fallback_shape)

        return candidates

    @staticmethod
    def _build_candidate_gpu_specs(
        *,
        specs_payload: Optional[dict[str, Any]],
        requested_accelerator: Optional[str],
        requested_shape: Optional[RuntimeShape],
        requested_variant: Optional[RuntimeVariant] = None,
    ) -> list[dict[str, Any]]:
        return ColabBridge._build_candidate_runtime_specs(
            specs_payload=specs_payload,
            requested_accelerator=requested_accelerator,
            requested_shape=requested_shape,
            requested_variant=requested_variant,
        )

    @staticmethod
    def _build_unavailable_error(
        *,
        reason: ColabUnavailableReason,
        tried_specs: list[str],
        raw_error: str,
        explicit_profile: Optional[str] = None,
    ) -> ColabRuntimeUnavailableError:
        if reason == "FAILED_PRECONDITION":
            if explicit_profile:
                return ColabRuntimeUnavailableError(
                    reason=reason,
                    status_code=409,
                    tried_specs=tried_specs,
                    raw_error=raw_error,
                    user_message=(
                        f"Seçtiğiniz donanım ({explicit_profile}) şu an kapasite dışı veya "
                        "hesabınızda kullanılamıyor; otomatik olarak başka bir GPU'ya (ör. T4) "
                        "geçilmedi. Farklı bir profil seçip tekrar deneyebilirsiniz."
                    ),
                )
            tried_text = ", ".join(tried_specs) if tried_specs else "Varsayılan GPU"
            return ColabRuntimeUnavailableError(
                reason=reason,
                status_code=409,
                tried_specs=tried_specs,
                raw_error=raw_error,
                user_message=(
                    "Google Colab şu an hesabına GPU atayamadı. Olası sebepler: seçilen GPU için boş "
                    "kapasite yok, Colab GPU kullanım kotan doldu veya açık kalmış başka bir Colab "
                    f"runtime'ın var. Denenen GPU'lar: {tried_text}. Farklı bir GPU seç, "
                    "colab.research.google.com üzerindeki açık runtime'ları kapat veya bir süre sonra tekrar dene. "
                    "İlk kez yeni bir Google hesabıyla bağlanıyorsanız önce https://colab.research.google.com "
                    "adresini bir kez açıp kullanım koşullarını onaylayın."
                ),
            )
        if reason == "RESOURCE_EXHAUSTED":
            return ColabRuntimeUnavailableError(
                reason=reason,
                status_code=429,
                tried_specs=tried_specs,
                raw_error=raw_error,
                user_message="Google Colab istek sınırına ulaşıldı. Birkaç dakika sonra tekrar dene.",
            )
        if reason == "DEADLINE_EXCEEDED":
            return ColabRuntimeUnavailableError(
                reason=reason,
                status_code=504,
                tried_specs=tried_specs,
                raw_error=raw_error,
                user_message="Google Colab GPU oturumu başlatılırken zaman aşımına uğradı. Lütfen tekrar dene.",
            )
        return ColabRuntimeUnavailableError(
            reason=reason,
            status_code=401 if reason == "UNAUTHENTICATED" else 403,
            tried_specs=tried_specs,
            raw_error=raw_error,
            user_message=(
                "Google Colab API erişimi reddedildi. Lütfen yeniden giriş yap veya Google Cloud "
                "projesinde Colab API yetkisini kontrol et."
            ),
        )

    async def start_runtime(
        self,
        *,
        access_token: str,
        notebook_id: Optional[str] = None,
        runtime_endpoint: Optional[str] = None,
        accelerator: Optional[str] = None,
        shape: Optional[RuntimeShape] = None,
        variant: Optional[RuntimeVariant] = None,
        reuse_existing: bool = True,
    ) -> ColabRuntimeStartResult:
        endpoint = self._validate_mcp_endpoint(runtime_endpoint)
        safe_notebook_id = validate_notebook_id(notebook_id)
        requested_accelerator = validate_accelerator(accelerator)
        requested_shape = shape
        effective_variant: Optional[RuntimeVariant] = (
            None if variant in (None, "VARIANT_UNSPECIFIED") else variant
        )
        if effective_variant == "VARIANT_CPU" and requested_accelerator not in (None, "NONE"):
            raise ValueError("Cannot specify a GPU accelerator when variant is VARIANT_CPU.")
        if effective_variant == "VARIANT_CPU":
            requested_accelerator = None
        is_explicit_selection = bool(
            requested_accelerator is not None or effective_variant is not None
        )

        runtime_session_id: Optional[str] = None
        runtime_name: Optional[str] = None
        created_new_runtime = False
        provisioned_variant: RuntimeVariant = effective_variant or "VARIANT_GPU"
        provisioned_accelerator: Optional[str] = None
        provisioned_shape: Optional[RuntimeShape] = None
        fallback_notice: Optional[str] = None
        mcp_error: Optional[Exception] = None
        mcp_reason: Optional[ColabUnavailableReason] = None
        tried_specs: list[str] = []

        async def _cleanup_created_runtime() -> None:
            if not created_new_runtime or not runtime_name:
                return
            try:
                await self._call_mcp_tool(
                    tool_name="delete_runtime",
                    arguments={"name": runtime_name, "allowMissing": True},
                    access_token=access_token,
                    endpoint=endpoint,
                    timeout_seconds=20.0,
                )
            except Exception as cleanup_exc:
                logger.warning(
                    "Failed to delete orphaned runtime '%s' after start failure: %s",
                    runtime_name,
                    cleanup_exc,
                )

        try:
            if reuse_existing:
                listed = await self._call_mcp_tool(
                    tool_name="list_runtimes",
                    arguments={},
                    access_token=access_token,
                    endpoint=endpoint,
                    timeout_seconds=30.0,
                )
                raw_runtimes = listed.get("runtimes") or []
                if isinstance(raw_runtimes, list):
                    for rt in raw_runtimes:
                        if not isinstance(rt, dict) or not rt.get("name"):
                            continue
                        spec = rt.get("runtimeSpec") or rt.get("runtime_spec") or {}
                        if not isinstance(spec, dict):
                            continue
                        rt_variant = _normalize_variant(spec.get("variant"))
                        rt_acc = str(spec.get("accelerator") or "NONE").strip().upper()
                        rt_shape = _normalize_shape(spec.get("shape", "SHAPE_STANDARD"))
                        if effective_variant is not None:
                            if rt_variant != effective_variant:
                                continue
                        elif requested_accelerator == "NONE":
                            if rt_variant != "VARIANT_CPU":
                                continue
                        elif rt_variant != "VARIANT_GPU":
                            continue
                        if requested_accelerator and requested_accelerator != "NONE":
                            if rt_acc != requested_accelerator:
                                continue
                        if requested_shape and rt_shape != requested_shape:
                            continue
                        runtime_name = str(rt["name"])
                        provisioned_variant = rt_variant
                        provisioned_accelerator = (
                            None if rt_variant == "VARIANT_CPU" or rt_acc == "NONE" else rt_acc
                        )
                        provisioned_shape = rt_shape
                        break

            if not runtime_name:
                specs_payload: Optional[dict[str, Any]] = None
                should_query_specs = (not is_explicit_selection) or (
                    effective_variant == "VARIANT_GPU" and requested_accelerator in (None, "NONE")
                )
                if should_query_specs:
                    try:
                        specs_payload = await self._call_mcp_tool(
                            tool_name="list_runtime_specs",
                            arguments={},
                            access_token=access_token,
                            endpoint=endpoint,
                            timeout_seconds=30.0,
                        )
                    except Exception as specs_exc:
                        if not is_explicit_selection:
                            raise
                        logger.debug(
                            "list_runtime_specs unavailable during explicit runtime start (%s): %s",
                            effective_variant,
                            specs_exc,
                        )

                candidates = self._build_candidate_runtime_specs(
                    specs_payload=specs_payload,
                    requested_accelerator=requested_accelerator,
                    requested_shape=requested_shape,
                    requested_variant=effective_variant,
                )

                created: Optional[dict[str, Any]] = None
                chosen_spec: Optional[dict[str, Any]] = None
                explicit_profile_label: Optional[str] = None
                for candidate in candidates:
                    cand_variant = _normalize_variant(candidate.get("variant"))
                    cand_acc = str(candidate.get("accelerator") or "").strip().upper()
                    cand_shape = _normalize_shape(candidate.get("shape"))
                    if cand_variant == "VARIANT_CPU":
                        spec_label = f"CPU · {_shape_display_label(cand_shape)}"
                    elif cand_acc:
                        spec_label = f"{cand_acc} ({_shape_display_label(cand_shape)})"
                    else:
                        spec_label = f"{cand_variant} ({_shape_display_label(cand_shape)})"
                    tried_specs.append(spec_label)
                    if is_explicit_selection:
                        explicit_profile_label = (
                            f"CPU · {_shape_display_label(cand_shape)}"
                            if cand_variant == "VARIANT_CPU"
                            else (
                                f"NVIDIA {cand_acc} · {_shape_display_label(cand_shape)}"
                                if cand_variant == "VARIANT_GPU" and cand_acc
                                else spec_label
                            )
                        )
                    try:
                        created = await self._create_runtime_with_retries(
                            spec=candidate,
                            access_token=access_token,
                            endpoint=endpoint,
                        )
                        chosen_spec = candidate
                        break
                    except Exception as create_exc:
                        mcp_error = create_exc
                        reason = _classify_mcp_error_reason(create_exc)
                        mcp_reason = reason
                        if reason == "FAILED_PRECONDITION":
                            logger.info(
                                "Colab runtime spec %s returned FAILED_PRECONDITION%s",
                                spec_label,
                                "; strict mode blocks fallback."
                                if is_explicit_selection
                                else "; trying next eligible spec.",
                            )
                            continue
                        raise

                if created is None or chosen_spec is None:
                    raise self._build_unavailable_error(
                        reason=mcp_reason or "FAILED_PRECONDITION",
                        tried_specs=tried_specs,
                        raw_error=str(mcp_error or "Precondition check failed."),
                        explicit_profile=explicit_profile_label if is_explicit_selection else None,
                    )

                created_name = created.get("name")
                if not created_name:
                    raise ColabBridgeError("Colab MCP create_runtime response missing runtime 'name'.")
                runtime_name = str(created_name)
                created_new_runtime = True
                provisioned_variant = _normalize_variant(chosen_spec.get("variant"))
                chosen_acc = str(chosen_spec.get("accelerator") or "").strip().upper()
                provisioned_accelerator = (
                    None
                    if provisioned_variant == "VARIANT_CPU" or not chosen_acc
                    else chosen_acc
                )
                provisioned_shape = _normalize_shape(chosen_spec.get("shape"))

            session_data = await self._call_mcp_tool(
                tool_name="create_session",
                arguments={"parent": runtime_name},
                access_token=access_token,
                endpoint=endpoint,
                timeout_seconds=60.0,
            )
            session_name = session_data.get("name")
            if not session_name:
                raise ColabBridgeError("Colab MCP create_session response missing session 'name'.")
            runtime_session_id = str(session_name)
        except (ColabRuntimeUnavailableError, ValueError):
            await _cleanup_created_runtime()
            raise
        except Exception as exc:
            await _cleanup_created_runtime()
            mcp_error = exc
            mcp_reason = _classify_mcp_error_reason(exc)
            if mcp_reason in ("UNAUTHENTICATED", "PERMISSION_DENIED"):
                raise self._build_unavailable_error(
                    reason=mcp_reason,
                    tried_specs=tried_specs,
                    raw_error=str(exc),
                ) from exc

        if runtime_session_id is None:
            cli_bin = shutil.which(self._settings.colab_cli_bin)
            if cli_bin:
                cli_args = ["runtime", "start", "--json"]
                if safe_notebook_id:
                    cli_args.extend(["--notebook-id", safe_notebook_id])
                try:
                    cli_res = await self._run_colab_cli(cli_args, timeout_seconds=90.0)
                    if cli_res.exit_code != 0:
                        raise ColabBridgeError(cli_res.stderr or "colab CLI failed to start runtime")
                    parsed = json.loads(cli_res.stdout) if cli_res.stdout.strip().startswith("{") else {}
                    runtime_session_id = str(
                        parsed.get("runtime_session_id")
                        or parsed.get("session_id")
                        or uuid.uuid4()
                    )
                except Exception as cli_exc:
                    raise ColabBridgeError(
                        f"Unable to connect to Colab GPU runtime via MCP ({mcp_error}) "
                        f"or local colab CLI ({cli_exc})."
                    ) from cli_exc
            else:
                if mcp_reason is not None:
                    raise self._build_unavailable_error(
                        reason=mcp_reason,
                        tried_specs=tried_specs,
                        raw_error=str(mcp_error or ""),
                    ) from mcp_error
                raise ColabBridgeError(
                    f"Google Colab GPU runtime bağlantısı kurulamadı: {mcp_error}"
                ) from mcp_error

        gpu: Optional[GpuInfo] = None
        if provisioned_variant == "VARIANT_CPU":
            try:
                gpu = await self.query_gpu_info(
                    access_token=access_token,
                    runtime_session_id=runtime_session_id,
                    runtime_endpoint=endpoint,
                )
            except Exception as gpu_exc:
                reason = _classify_mcp_error_reason(gpu_exc)
                if reason in ("UNAUTHENTICATED", "PERMISSION_DENIED"):
                    await _cleanup_created_runtime()
                    raise
                logger.debug(
                    "No GPU detected on VARIANT_CPU runtime %s (expected): %s",
                    runtime_session_id,
                    gpu_exc,
                )
                gpu = None
        else:
            try:
                gpu = await self.query_gpu_info(
                    access_token=access_token,
                    runtime_session_id=runtime_session_id,
                    runtime_endpoint=endpoint,
                )
            except Exception:
                await _cleanup_created_runtime()
                raise
        system_ram_total_gb = await self.query_system_ram_gb(
            access_token=access_token,
            runtime_session_id=runtime_session_id,
            runtime_endpoint=endpoint,
        )
        return ColabRuntimeStartResult(
            runtime_session_id=runtime_session_id,
            gpu=gpu,
            endpoint=endpoint,
            system_ram_total_gb=system_ram_total_gb,
            provisioned_accelerator=provisioned_accelerator,
            provisioned_shape=provisioned_shape,
            fallback_notice=fallback_notice,
        )

    async def execute_code(
        self,
        *,
        access_token: str,
        runtime_session_id: str,
        code: str,
        timeout_seconds: int = 300,
        runtime_endpoint: Optional[str] = None,
        _allow_cli_fallback: bool = True,
    ) -> ColabExecutionResult:
        if not runtime_session_id or not isinstance(runtime_session_id, str):
            raise ColabBridgeError("Active Colab runtime_session_id is missing or invalid.")
        validated_endpoint = self._validate_mcp_endpoint(runtime_endpoint)
        started = time.perf_counter()

        async def _dispatch() -> ColabExecutionResult:
            mcp_error: Optional[Exception] = None
            try:
                exec_args: dict[str, Any] = {
                    "code": code,
                    "executionId": str(uuid.uuid4()),
                }
                if "/sessions/" in runtime_session_id:
                    exec_args["session"] = runtime_session_id
                else:
                    exec_args["runtime"] = runtime_session_id

                res = await self._call_mcp_tool(
                    tool_name="execute_code",
                    arguments=exec_args,
                    access_token=access_token,
                    endpoint=validated_endpoint,
                    timeout_seconds=float(timeout_seconds) + 5.0,
                )
                elapsed_ms = int((time.perf_counter() - started) * 1000)
                stdout = str(res.get("stdout", ""))
                stderr = str(res.get("stderr", ""))

                result_val = res.get("result")
                if not stdout and result_val is not None:
                    if isinstance(result_val, dict):
                        plain = result_val.get("text/plain")
                        if plain is not None:
                            stdout = str(plain)
                    elif isinstance(result_val, str):
                        stdout = result_val

                exec_error = res.get("executionError") or res.get("execution_error")
                timed_out = bool(res.get("timed_out", False))
                if exec_error:
                    err_detail = _format_execution_error(exec_error)
                    stderr = f"{stderr}\n{err_detail}".strip() if stderr else err_detail
                    exit_code = 1
                    status_val: Literal["ok", "error", "timeout", "cancelled"] = "error"
                else:
                    raw_exit = res.get("exit_code")
                    exit_code = int(raw_exit) if raw_exit is not None else 0
                    raw_status = res.get("status")
                    if raw_status in ("ok", "error", "timeout", "cancelled"):
                        status_val = raw_status
                    else:
                        status_val = (
                            "timeout" if timed_out else ("ok" if exit_code == 0 else "error")
                        )

                raw_duration = res.get("duration_ms")
                duration_ms = int(raw_duration) if raw_duration is not None else elapsed_ms
                return ColabExecutionResult(
                    status=status_val,
                    stdout=stdout,
                    stderr=stderr,
                    exit_code=exit_code,
                    duration_ms=duration_ms,
                    timed_out=timed_out,
                )
            except ValueError:
                raise
            except Exception as exc:
                reason = _classify_mcp_error_reason(exc)
                if reason in ("UNAUTHENTICATED", "PERMISSION_DENIED"):
                    raise ColabBridgeError(str(exc)) from exc
                if not _allow_cli_fallback:
                    raise ColabBridgeError(
                        f"Colab MCP execution failed (CLI fallback disabled for secret payload): {exc}"
                    ) from exc
                mcp_error = exc

            try:
                return await self._run_colab_cli(
                    [
                        "exec",
                        "--session-id",
                        runtime_session_id,
                        "--code",
                        code,
                    ],
                    timeout_seconds=float(timeout_seconds),
                )
            except Exception as cli_exc:
                raise ColabBridgeError(
                    f"Colab code execution failed via MCP ({mcp_error}) and CLI ({cli_exc})."
                ) from cli_exc

        try:
            return await asyncio.wait_for(_dispatch(), timeout=float(timeout_seconds))
        except asyncio.TimeoutError:
            elapsed = int((time.perf_counter() - started) * 1000)
            return ColabExecutionResult(
                status="timeout",
                stdout="",
                stderr=f"Cell execution exceeded {timeout_seconds} seconds."
                if timeout_seconds
                else "Cell execution timed out.",
                exit_code=-1,
                duration_ms=elapsed,
                timed_out=True,
            )

    async def execute_shell(
        self,
        *,
        access_token: str,
        runtime_session_id: str,
        command: str,
        timeout_seconds: int = 300,
        runtime_endpoint: Optional[str] = None,
    ) -> ColabExecutionResult:
        wrapped = (
            "import subprocess, sys\n"
            f"_proc = subprocess.run({command!r}, shell=True, capture_output=True, text=True, timeout={int(timeout_seconds)})\n"
            "if _proc.stdout: sys.stdout.write(_proc.stdout)\n"
            "if _proc.stderr: sys.stderr.write(_proc.stderr)\n"
            "if _proc.returncode != 0: raise SystemExit(_proc.returncode)\n"
        )
        return await self.execute_code(
            access_token=access_token,
            runtime_session_id=runtime_session_id,
            code=wrapped,
            timeout_seconds=timeout_seconds,
            runtime_endpoint=runtime_endpoint,
        )

    async def run_script_with_env(
        self,
        *,
        access_token: str,
        runtime_session_id: str,
        script_path: str,
        args: list[str],
        env_vars: dict[str, str],
        timeout_seconds: int = 300,
        runtime_endpoint: Optional[str] = None,
    ) -> ColabExecutionResult:
        """
        Execute a Python runtime script on Colab passing secrets strictly via a 0600
        temp file decoded from base64 into subprocess `env=...` (never CLI argv or
        persistent IPython globals), unlinked immediately after `subprocess.run`.
        """
        env_b64 = base64.b64encode(json.dumps(env_vars).encode("utf-8")).decode("ascii")
        purge_lines = "\n".join(_ipython_history_purge_lines("        ")) + "\n" if env_vars else ""
        wrapped = (
            "def _colab_run_script():\n"
            "    import base64, json, os, subprocess, sys, tempfile\n"
            f"    _env_b64 = {env_b64!r}\n"
            "    _sec_path = None\n"
            "    _env = dict(os.environ)\n"
            "    _loaded_keys = []\n"
            "    try:\n"
            "        _fd, _sec_path = tempfile.mkstemp(prefix='.sb_env_')\n"
            "        os.chmod(_sec_path, 0o600)\n"
            "        with os.fdopen(_fd, 'wb') as _sf:\n"
            "            _sf.write(base64.b64decode(_env_b64.encode('ascii')))\n"
            "        with open(_sec_path, 'r', encoding='utf-8') as _rf:\n"
            "            _secrets = json.loads(_rf.read())\n"
            "        for _k, _v in _secrets.items():\n"
            "            _env[str(_k)] = str(_v)\n"
            "            _loaded_keys.append(str(_k))\n"
            "        del _secrets\n"
            f"        _cmd = [sys.executable, {script_path!r}, *{args!r}]\n"
            f"        _proc = subprocess.run(_cmd, env=_env, capture_output=True, text=True, timeout={int(timeout_seconds)})\n"
            "        if _proc.stdout: sys.stdout.write(_proc.stdout)\n"
            "        if _proc.stderr: sys.stderr.write(_proc.stderr)\n"
            "        if _proc.returncode != 0: raise SystemExit(_proc.returncode)\n"
            "    finally:\n"
            "        for _k in _loaded_keys:\n"
            "            _env.pop(_k, None)\n"
            "        del _env, _env_b64, _loaded_keys\n"
            "        if _sec_path and os.path.exists(_sec_path):\n"
            "            os.unlink(_sec_path)\n"
            + purge_lines
            + "try:\n"
            "    _colab_run_script()\n"
            "finally:\n"
            "    del _colab_run_script\n"
        )
        return await self.execute_code(
            access_token=access_token,
            runtime_session_id=runtime_session_id,
            code=wrapped,
            timeout_seconds=timeout_seconds,
            runtime_endpoint=runtime_endpoint,
            _allow_cli_fallback=not bool(env_vars),
        )

    async def query_gpu_info(
        self,
        *,
        access_token: str,
        runtime_session_id: str,
        runtime_endpoint: Optional[str] = None,
    ) -> GpuInfo:
        result = await self.execute_shell(
            access_token=access_token,
            runtime_session_id=runtime_session_id,
            command=NVIDIA_SMI_QUERY_CMD,
            timeout_seconds=90,
            runtime_endpoint=runtime_endpoint,
        )
        if result.timed_out:
            result = await self.execute_shell(
                access_token=access_token,
                runtime_session_id=runtime_session_id,
                command=NVIDIA_SMI_QUERY_CMD,
                timeout_seconds=90,
                runtime_endpoint=runtime_endpoint,
            )
        if result.exit_code != 0 or result.timed_out:
            raise ColabBridgeError(
                f"Failed to query GPU via nvidia-smi: {result.stderr or result.status}"
            )
        return parse_nvidia_smi_output(result.stdout)

    async def query_system_ram_gb(
        self,
        *,
        access_token: str,
        runtime_session_id: str,
        runtime_endpoint: Optional[str] = None,
    ) -> Optional[float]:
        """Measure actual host RAM from `/proc/meminfo` MemTotal on the active Colab runtime."""
        code = (
            "with open('/proc/meminfo', 'r', encoding='utf-8') as _f:\n"
            "    for _line in _f:\n"
            "        if _line.startswith('MemTotal:'):\n"
            "            print(_line.strip())\n"
            "            break\n"
        )
        try:
            result = await self.execute_code(
                access_token=access_token,
                runtime_session_id=runtime_session_id,
                code=code,
                timeout_seconds=45,
                runtime_endpoint=runtime_endpoint,
            )
            if result.exit_code != 0 or result.timed_out:
                return None
            return parse_meminfo_total_gb(result.stdout)
        except Exception as exc:
            logger.warning("Could not measure /proc/meminfo MemTotal on Colab: %s", exc)
            return None

    async def touch_activity_file(
        self,
        *,
        access_token: str,
        runtime_session_id: str,
        timestamp: float,
        runtime_endpoint: Optional[str] = None,
    ) -> None:
        code = (
            f"with open({ACTIVITY_TIMESTAMP_PATH!r}, 'w', encoding='utf-8') as _f:\n"
            f"    _f.write(f'{timestamp:.3f}\\n')\n"
        )
        await self.execute_code(
            access_token=access_token,
            runtime_session_id=runtime_session_id,
            code=code,
            timeout_seconds=15,
            runtime_endpoint=runtime_endpoint,
        )

    async def bootstrap_runtime_scripts(
        self,
        *,
        access_token: str,
        runtime_session_id: str,
        backend_callback_url: Optional[str] = None,
        watchdog_secret: Optional[str] = None,
        runtime_endpoint: Optional[str] = None,
        scripts_dir: Optional[Path] = None,
    ) -> ColabExecutionResult:
        """
        Upload local runtime_scripts (download_model.py, start_llama_server.py, watchdog_daemon.py)
        to Colab's /content/runtime_scripts with 0755 permissions and optionally spawn the
        independent watchdog OS daemon using WATCHDOG_SHARED_SECRET via environment variable.
        """
        source_dir = scripts_dir or RUNTIME_SCRIPTS_DIR
        scripts: dict[str, bytes] = {}
        for filename in BOOTSTRAP_SCRIPT_NAMES:
            script_path = source_dir / filename
            if not script_path.is_file():
                raise ColabBridgeError(
                    f"Required runtime script missing on backend host: {script_path}"
                )
            scripts[filename] = script_path.read_bytes()

        code = build_runtime_bootstrap_code(
            scripts=scripts,
            backend_callback_url=backend_callback_url,
            watchdog_secret=watchdog_secret,
        )
        has_watchdog_secret = bool(watchdog_secret and watchdog_secret.strip())
        return await self.execute_code(
            access_token=access_token,
            runtime_session_id=runtime_session_id,
            code=code,
            timeout_seconds=60,
            runtime_endpoint=runtime_endpoint,
            _allow_cli_fallback=not has_watchdog_secret,
        )

    async def stop_runtime(
        self,
        *,
        access_token: str,
        runtime_session_id: str,
        runtime_endpoint: Optional[str] = None,
    ) -> None:
        if not runtime_session_id or not isinstance(runtime_session_id, str):
            return
        unassign_code = (
            "try:\n"
            "    from google.colab import runtime\n"
            "    runtime.unassign()\n"
            "except Exception as exc:\n"
            "    print(f'unassign notice: {exc}')\n"
        )
        try:
            await self.execute_code(
                access_token=access_token,
                runtime_session_id=runtime_session_id,
                code=unassign_code,
                timeout_seconds=20,
                runtime_endpoint=runtime_endpoint,
            )
        except Exception as exc:
            logger.debug("Kernel unassign call ended early during stop_runtime: %s", exc)

        runtime_name = runtime_session_id.split("/sessions/")[0]
        try:
            await self._call_mcp_tool(
                tool_name="delete_runtime",
                arguments={"name": runtime_name, "allowMissing": True},
                access_token=access_token,
                endpoint=runtime_endpoint,
                timeout_seconds=20.0,
            )
            return
        except Exception as exc:
            logger.debug("MCP delete_runtime fallback triggered: %s", exc)

        try:
            await self._run_colab_cli(
                ["runtime", "stop", "--session-id", runtime_session_id],
                timeout_seconds=20.0,
            )
        except Exception as exc:
            logger.debug("CLI stop_runtime completed with notice: %s", exc)
            return

    async def check_llama_server_health(self, llama_server_url: str) -> bool:
        url = f"{llama_server_url.rstrip('/')}/health"
        try:
            async with managed_http_client(self._http_client, timeout=5.0) as client:
                resp = await client.get(url)
            return resp.status_code == 200
        except Exception:
            return False

    @staticmethod
    def _validate_loopback_host_port(host: str, port: int) -> tuple[str, int]:
        cleaned = host.strip().lower().rstrip(".")
        if cleaned not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError(f"Remote llama-server relay host must be loopback, got: {host!r}")
        port_int = int(port)
        if not (1 <= port_int <= 65535):
            raise ValueError(f"Remote llama-server relay port out of range: {port!r}")
        formatted_host = f"[{cleaned}]" if cleaned == "::1" else cleaned
        return formatted_host, port_int

    async def check_remote_llama_health(
        self,
        *,
        access_token: str,
        runtime_session_id: str,
        runtime_endpoint: Optional[str] = None,
        host: str = "127.0.0.1",
        port: int = 8080,
    ) -> bool:
        """Verify remote Colab `127.0.0.1:8080/health` over Colab MCP when no local tunnel is present."""
        safe_host, safe_port = self._validate_loopback_host_port(host, port)
        health_url = f"http://{safe_host}:{safe_port}/health"
        code = (
            "import json, urllib.request\n"
            f"with urllib.request.urlopen({health_url!r}, timeout=5) as _r:\n"
            "    _status = getattr(_r, 'status', 200)\n"
            "    _body = _r.read().decode('utf-8', 'replace')\n"
            "    print(json.dumps({'status': _status, 'body': _body}))\n"
        )
        try:
            res = await self.execute_code(
                access_token=access_token,
                runtime_session_id=runtime_session_id,
                code=code,
                timeout_seconds=15,
                runtime_endpoint=runtime_endpoint,
            )
            if res.status != "ok" or res.exit_code != 0:
                return False
            for line in reversed(res.stdout.splitlines()):
                stripped = line.strip()
                if stripped.startswith("{") and stripped.endswith("}"):
                    try:
                        obj = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, dict):
                        return int(obj.get("status", 0)) == 200
            return False
        except Exception:
            return False

    async def relay_remote_llama_chat_completion(
        self,
        *,
        access_token: str,
        runtime_session_id: str,
        payload: dict[str, Any],
        runtime_endpoint: Optional[str] = None,
        host: str = "127.0.0.1",
        port: int = 8080,
        timeout_seconds: int = 120,
    ) -> dict[str, Any]:
        """Relay a `/v1/chat/completions` request to remote Colab `127.0.0.1:8080` over Colab MCP."""
        safe_host, safe_port = self._validate_loopback_host_port(host, port)
        relay_payload = dict(payload)
        relay_payload["stream"] = False
        encoded_payload = base64.b64encode(json.dumps(relay_payload).encode("utf-8")).decode("ascii")
        target_url = f"http://{safe_host}:{safe_port}/v1/chat/completions"
        code = (
            "import base64, json, urllib.error, urllib.request\n"
            f"_raw = base64.b64decode({encoded_payload!r}.encode('ascii'))\n"
            f"_req = urllib.request.Request({target_url!r}, data=_raw, headers={{'Content-Type': 'application/json', 'Accept': 'application/json'}}, method='POST')\n"
            "try:\n"
            f"    with urllib.request.urlopen(_req, timeout={int(timeout_seconds)}) as _resp:\n"
            "        print(json.dumps({'ok': True, 'data': json.loads(_resp.read().decode('utf-8'))}))\n"
            "except urllib.error.HTTPError as _exc:\n"
            "    _err_body = _exc.read().decode('utf-8', 'replace')[:400]\n"
            "    print(json.dumps({'ok': False, 'status': _exc.code, 'error': _err_body}))\n"
        )
        res = await self.execute_code(
            access_token=access_token,
            runtime_session_id=runtime_session_id,
            code=code,
            timeout_seconds=timeout_seconds + 10,
            runtime_endpoint=runtime_endpoint,
        )
        if res.status != "ok" or res.exit_code != 0:
            raise ColabBridgeError(
                f"Remote llama-server relay failed: {res.stderr or res.stdout or res.status}"
            )
        for line in reversed(res.stdout.splitlines()):
            stripped = line.strip()
            if stripped.startswith("{") and stripped.endswith("}"):
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    if not parsed.get("ok"):
                        raise ColabBridgeError(
                            f"Remote llama-server returned HTTP {parsed.get('status')}: {parsed.get('error')}"
                        )
                    data = parsed.get("data")
                    if isinstance(data, dict):
                        return data
        raise ColabBridgeError("Remote llama-server relay returned no valid JSON response.")


_default_colab_bridge: Optional[ColabBridge] = None


def get_colab_bridge() -> ColabBridge:
    global _default_colab_bridge
    if _default_colab_bridge is None:
        _default_colab_bridge = ColabBridge(settings=get_settings())
    return _default_colab_bridge
