"""Colab GPU runtime injection scripts for Colab Agent IDE (v2.0).

This package bundles standalone, zero-OOM, stdlib-first Python scripts injected into
the Google Colab Linux GPU runtime:
- ``download_model.py``: Downloads GGUF weights directly to local Colab NVMe (``/content/models``).
- ``start_llama_server.py``: Launches an isolated ``llama-server`` OS process with real ``nvidia-smi``
  dynamic q8_0 KV-cache context sizing and ``/health`` gating.
- ``watchdog_daemon.py``: Independent OS process (never a Python thread) enforcing 25-minute warning
  and 30-minute autosave + ``runtime.unassign()`` GPU protection.
"""

from __future__ import annotations

from pathlib import Path

from . import download_model, drive_cache, start_llama_server, watchdog_daemon
from .download_model import (
    DEFAULT_HF_TOKEN_ENV,
    DEFAULT_MODELS_DIR,
    FORBIDDEN_DRIVE_PREFIX,
    DownloadResult,
    build_hf_resolve_url,
    check_disk_space,
    is_trusted_hf_host,
    resolve_hf_token,
    validate_local_nvme_dest,
    validate_repo_and_filename,
)
from .download_model import download_model as download_model_to_nvme
from .drive_cache import (
    DEFAULT_FOLDER_NAME,
    DEFAULT_TOKEN_ENV,
    DriveCacheError,
    DriveFileEntry,
    find_cached_file,
    find_or_create_cache_folder,
    resolve_drive_token,
    restore_model_from_drive,
    store_model_to_drive,
    validate_gguf_filename,
)
from .start_llama_server import (
    DEFAULT_CUDA_OVERHEAD_GB,
    DEFAULT_HOST,
    DEFAULT_NGL,
    DEFAULT_PORT,
    MAX_CTX,
    MIN_CTX,
    NVIDIA_SMI_CMD,
    DynamicContextPlan,
    GpuMemoryInfo,
    InsufficientVRAMError,
    ServerStartResult,
    build_llama_server_command,
    calculate_dynamic_ctx,
    estimate_q8_kv_gb_per_token,
    parse_nvidia_smi_output,
    query_gpu_memory,
    stop_llama_server,
)
from .start_llama_server import (
    DEFAULT_LOG_FILE as DEFAULT_LLAMA_LOG_FILE,
)
from .start_llama_server import (
    DEFAULT_PID_FILE as DEFAULT_LLAMA_PID_FILE,
)
from .start_llama_server import (
    start_llama_server as launch_llama_server,
)
from .watchdog_daemon import (
    DEFAULT_ACTIVITY_FILE,
    DEFAULT_AUTOSAVE_DIR,
    DEFAULT_WATCHDOG_SECRET_ENV,
    DEFAULT_WORKSPACE_DIR,
    POLL_INTERVAL_SECONDS,
    SHUTDOWN_THRESHOLD_SECONDS,
    WARNING_THRESHOLD_SECONDS,
    AutosaveArtifacts,
    WatchdogDecision,
    evaluate_watchdog_state,
    read_last_activity_ts,
    resolve_backend_url,
    resolve_watchdog_secret,
    save_workspace_and_logs,
    spawn_watchdog_daemon,
    stop_watchdog_daemon,
    touch_activity_file,
)
from .watchdog_daemon import (
    DEFAULT_LOG_FILE as DEFAULT_WATCHDOG_LOG_FILE,
)
from .watchdog_daemon import (
    DEFAULT_PID_FILE as DEFAULT_WATCHDOG_PID_FILE,
)

RUNTIME_SCRIPTS_DIR = Path(__file__).resolve().parent
AVAILABLE_SCRIPTS = ("download_model.py", "drive_cache.py", "start_llama_server.py", "watchdog_daemon.py")


def get_script_path(script_name: str) -> Path:
    """Return the absolute path to one of the bundled Colab runtime scripts."""
    if script_name not in AVAILABLE_SCRIPTS:
        raise ValueError(
            f"Unknown runtime script '{script_name}'. Expected one of: {', '.join(AVAILABLE_SCRIPTS)}."
        )
    return RUNTIME_SCRIPTS_DIR / script_name


def load_script_source(script_name: str) -> str:
    """Read UTF-8 source text of a bundled Colab runtime script for remote injection."""
    return get_script_path(script_name).read_text(encoding="utf-8")


__all__ = [
    "AVAILABLE_SCRIPTS",
    "DEFAULT_ACTIVITY_FILE",
    "DEFAULT_AUTOSAVE_DIR",
    "DEFAULT_CUDA_OVERHEAD_GB",
    "DEFAULT_FOLDER_NAME",
    "DEFAULT_HF_TOKEN_ENV",
    "DEFAULT_HOST",
    "DEFAULT_LLAMA_LOG_FILE",
    "DEFAULT_LLAMA_PID_FILE",
    "DEFAULT_MODELS_DIR",
    "DEFAULT_NGL",
    "DEFAULT_PORT",
    "DEFAULT_TOKEN_ENV",
    "DEFAULT_WATCHDOG_LOG_FILE",
    "DEFAULT_WATCHDOG_PID_FILE",
    "DEFAULT_WATCHDOG_SECRET_ENV",
    "DEFAULT_WORKSPACE_DIR",
    "FORBIDDEN_DRIVE_PREFIX",
    "MAX_CTX",
    "MIN_CTX",
    "NVIDIA_SMI_CMD",
    "POLL_INTERVAL_SECONDS",
    "RUNTIME_SCRIPTS_DIR",
    "SHUTDOWN_THRESHOLD_SECONDS",
    "WARNING_THRESHOLD_SECONDS",
    "AutosaveArtifacts",
    "DownloadResult",
    "DriveCacheError",
    "DriveFileEntry",
    "DynamicContextPlan",
    "GpuMemoryInfo",
    "InsufficientVRAMError",
    "ServerStartResult",
    "WatchdogDecision",
    "build_hf_resolve_url",
    "build_llama_server_command",
    "calculate_dynamic_ctx",
    "check_disk_space",
    "download_model",
    "download_model_to_nvme",
    "drive_cache",
    "estimate_q8_kv_gb_per_token",
    "evaluate_watchdog_state",
    "find_cached_file",
    "find_or_create_cache_folder",
    "get_script_path",
    "is_trusted_hf_host",
    "launch_llama_server",
    "load_script_source",
    "parse_nvidia_smi_output",
    "query_gpu_memory",
    "read_last_activity_ts",
    "resolve_backend_url",
    "resolve_drive_token",
    "resolve_hf_token",
    "resolve_watchdog_secret",
    "restore_model_from_drive",
    "save_workspace_and_logs",
    "spawn_watchdog_daemon",
    "start_llama_server",
    "stop_llama_server",
    "stop_watchdog_daemon",
    "store_model_to_drive",
    "touch_activity_file",
    "validate_gguf_filename",
    "validate_local_nvme_dest",
    "validate_repo_and_filename",
    "watchdog_daemon",
]
