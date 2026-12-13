from __future__ import annotations

import asyncio
import json
import logging
import shlex
import time
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.config import Settings, get_settings
from app.schemas.models import (
    CompatibleModelsResponse,
    ModelDeployRequest,
    ModelDeployResponse,
)
from app.services.colab_bridge import ColabBridge, ColabBridgeError, get_colab_bridge
from app.services.drive_service import ensure_valid_access_token
from app.services.model_catalog import (
    CUDA_OVERHEAD_GB,
    calculate_required_vram_gb,
    evaluate_model_entry,
    get_compatible_models,
    get_model_spec,
)
from app.services.session_store import (
    SessionData,
    SessionStore,
    get_session_store,
    require_authenticated_session,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/models", tags=["models"])

MODEL_DOWNLOAD_TIMEOUT_SECONDS = 1800
LLAMA_HEALTH_TIMEOUT_SECONDS = 180
LLAMA_START_SHELL_TIMEOUT_SECONDS = 300
DEPLOY_ACTIVITY_KEEPALIVE_INTERVAL_SECONDS = 60.0

_FALLBACK_DEPLOY_LOCKS: dict[str, asyncio.Lock] = {}
_FALLBACK_LIFECYCLE_LOCKS: dict[str, asyncio.Lock] = {}
_INACTIVE_RUNTIME_STATES = frozenset({"stopping", "disconnected", "auto_closed", "error"})


def _get_session_deploy_lock(store: SessionStore, session_id: str) -> asyncio.Lock:
    getter = getattr(store, "get_deploy_lock", None)
    if callable(getter):
        lock = getter(session_id)
        if isinstance(lock, asyncio.Lock):
            return lock
    return _FALLBACK_DEPLOY_LOCKS.setdefault(session_id, asyncio.Lock())


def _get_session_lifecycle_lock(store: SessionStore, session_id: str) -> asyncio.Lock:
    getter = getattr(store, "get_lifecycle_lock", None)
    if callable(getter):
        lock = getter(session_id)
        if isinstance(lock, asyncio.Lock):
            return lock
    return _FALLBACK_LIFECYCLE_LOCKS.setdefault(session_id, asyncio.Lock())


def _is_runtime_active_for_deploy(
    session: SessionData,
    expected_runtime_sid: str,
) -> bool:
    return (
        bool(session.runtime_session_id)
        and session.runtime_session_id == expected_runtime_sid
        and session.runtime_state not in _INACTIVE_RUNTIME_STATES
    )


def _require_active_deploy_runtime(
    session: SessionData,
    expected_runtime_sid: str,
) -> str:
    if not _is_runtime_active_for_deploy(session, expected_runtime_sid):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Active Colab GPU runtime was stopped or replaced during model deployment.",
        )
    return expected_runtime_sid


def _parse_last_json_object(stdout_text: str) -> dict[str, Any]:
    stripped = stdout_text.strip()
    if not stripped:
        return {}
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    decoder = json.JSONDecoder()
    last_obj: dict[str, Any] = {}
    pos = 0
    length = len(stdout_text)
    while pos < length:
        idx = stdout_text.find("{", pos)
        if idx == -1:
            break
        try:
            parsed, end_idx = decoder.raw_decode(stdout_text, idx)
        except json.JSONDecodeError:
            pos = idx + 1
            continue
        if isinstance(parsed, dict):
            last_obj = parsed
        pos = end_idx
    return last_obj


def _extract_script_error_detail(
    res: Any,
    *,
    json_keys: tuple[str, ...] = ("error", "message"),
) -> str:
    """Extract the most informative error detail from a failed runtime script result."""
    err_json = _parse_last_json_object(getattr(res, "stdout", "") or "")
    for key in json_keys:
        val = str(err_json.get(key) or "").strip()
        if val:
            return val
    stderr_text = str(getattr(res, "stderr", "") or "").strip()
    if stderr_text:
        return stderr_text
    stdout_text = str(getattr(res, "stdout", "") or "").strip()
    if stdout_text:
        return stdout_text
    if getattr(res, "timed_out", False):
        return "execution timed out"
    return f"exit code {getattr(res, 'exit_code', 'unknown')}"


@router.get("/compatible", response_model=CompatibleModelsResponse)
async def list_compatible_models(
    vram_gb: Optional[float] = Query(default=None, ge=0.0, le=1024.0),
    session: SessionData = Depends(require_authenticated_session),
) -> CompatibleModelsResponse:
    if vram_gb is not None:
        available_vram = vram_gb
        gpu_name = session.gpu.name if session.gpu else None
    elif session.gpu is not None:
        available_vram = session.gpu.vram_total_gb
        gpu_name = session.gpu.name
    else:
        available_vram = 0.0
        gpu_name = None

    return get_compatible_models(available_vram_gb=available_vram, gpu_name=gpu_name)


@router.post("/deploy", response_model=ModelDeployResponse)
async def deploy_model(
    payload: ModelDeployRequest,
    session: SessionData = Depends(require_authenticated_session),
    settings: Settings = Depends(get_settings),
    store: SessionStore = Depends(get_session_store),
    bridge: ColabBridge = Depends(get_colab_bridge),
) -> ModelDeployResponse:
    spec = get_model_spec(payload.model_id)
    if spec is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown model_id '{payload.model_id}'.",
        )

    deploy_lock = _get_session_deploy_lock(store, session.session_id)
    lifecycle_lock = _get_session_lifecycle_lock(store, session.session_id)
    async with deploy_lock:
        async with lifecycle_lock:
            if (
                session.gpu is None
                or not session.runtime_session_id
                or session.runtime_state in _INACTIVE_RUNTIME_STATES
            ):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="No active Colab GPU runtime detected. Start a GPU runtime before deploying a model.",
                )
            target_runtime_sid = session.runtime_session_id
            target_runtime_endpoint = session.runtime_endpoint
            gpu_vram_total_gb = session.gpu.vram_total_gb
            llama_url = session.llama_server_url or settings.llama_server_base_url
            prev_activity_ts = session.last_activity_ts
            now = time.time()
            session.last_activity_ts = now
            session.warning_active = False
            if session.runtime_state == "warning_25m":
                session.runtime_state = "running"

        context_length = payload.context_length or spec.recommended_ctx
        scaled_kv_gb = round(
            spec.kv_cache_q8_0_gb * (context_length / max(1, spec.recommended_ctx)),
            2,
        )
        scaled_required_vram = calculate_required_vram_gb(
            spec.model_weight_gb,
            scaled_kv_gb,
            CUDA_OVERHEAD_GB,
        )
        if payload.context_length is not None:
            if scaled_required_vram > gpu_vram_total_gb:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=(
                        f"Model '{spec.id}' at ctx={context_length} requires {scaled_required_vram:.2f} GB VRAM, "
                        f"exceeding available {gpu_vram_total_gb:.2f} GB."
                    ),
                )
        else:
            evaluation = evaluate_model_entry(spec, gpu_vram_total_gb)
            if not evaluation.compatible:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=evaluation.locked_reason
                    or (
                        f"Model '{spec.id}' at ctx={context_length} requires {scaled_required_vram:.2f} GB VRAM, "
                        f"exceeding available {gpu_vram_total_gb:.2f} GB."
                    ),
                )

        model_path = f"/content/models/{spec.gguf_filename}"
        loaded_from_drive_cache = False
        drive_cached = False
        drive_file_id: Optional[str] = None
        drive_warning: Optional[str] = None
        drive_token: Optional[str] = None

        colab_token = await ensure_valid_access_token(
            session=session,
            settings=settings,
            store=store,
        )
        _require_active_deploy_runtime(session, target_runtime_sid)
        if payload.storage_target == "nvme_and_gdrive":
            drive_token = colab_token

        download_cmd = (
            "python3 /content/runtime_scripts/download_model.py "
            f"--repo-id {shlex.quote(spec.hf_repo_id)} "
            f"--filename {shlex.quote(spec.gguf_filename)} "
            "--dest-dir /content/models --json"
        )
        start_cmd = (
            "python3 /content/runtime_scripts/start_llama_server.py "
            f"--model-path {shlex.quote(model_path)} "
            "--host 127.0.0.1 --port 8080 "
            f"--ctx-size {int(context_length)} "
            f"--health-timeout {LLAMA_HEALTH_TIMEOUT_SECONDS} --json"
        )
        actual_context_length = context_length
        last_remote_touch = prev_activity_ts
        keepalive_stop = asyncio.Event()

        async def _refresh_activity(*, allow_remote_touch: bool = True) -> None:
            nonlocal last_remote_touch
            if not _is_runtime_active_for_deploy(session, target_runtime_sid):
                return
            tick_now = time.time()
            session.last_activity_ts = tick_now
            session.warning_active = False
            if session.runtime_state == "warning_25m":
                session.runtime_state = "running"
            if (
                allow_remote_touch
                and (tick_now - last_remote_touch) >= DEPLOY_ACTIVITY_KEEPALIVE_INTERVAL_SECONDS
            ):
                try:
                    fresh_token = await ensure_valid_access_token(
                        session=session,
                        settings=settings,
                        store=store,
                    )
                    if not _is_runtime_active_for_deploy(session, target_runtime_sid):
                        return
                    await bridge.touch_activity_file(
                        access_token=fresh_token,
                        runtime_session_id=target_runtime_sid,
                        timestamp=tick_now,
                        runtime_endpoint=target_runtime_endpoint,
                    )
                    last_remote_touch = tick_now
                except Exception as exc:
                    logger.debug("Non-fatal deploy activity touch error: %s", exc)

        async def _deploy_activity_keepalive() -> None:
            while not keepalive_stop.is_set():
                try:
                    await asyncio.wait_for(
                        keepalive_stop.wait(),
                        timeout=DEPLOY_ACTIVITY_KEEPALIVE_INTERVAL_SECONDS,
                    )
                    break
                except asyncio.TimeoutError:
                    await _refresh_activity(allow_remote_touch=True)

        keepalive_task = asyncio.create_task(_deploy_activity_keepalive())
        try:
            await _refresh_activity(allow_remote_touch=True)
            _require_active_deploy_runtime(session, target_runtime_sid)

            try:
                if payload.storage_target == "nvme_and_gdrive" and drive_token:
                    runtime_sid = _require_active_deploy_runtime(session, target_runtime_sid)
                    restore_res = await bridge.run_script_with_env(
                        access_token=colab_token,
                        runtime_session_id=runtime_sid,
                        script_path="/content/runtime_scripts/drive_cache.py",
                        args=[
                            "--mode",
                            "restore",
                            "--filename",
                            spec.gguf_filename,
                            "--dest-dir",
                            "/content/models",
                            "--json",
                        ],
                        env_vars={"GOOGLE_DRIVE_ACCESS_TOKEN": drive_token},
                        timeout_seconds=900,
                        runtime_endpoint=target_runtime_endpoint,
                    )
                    _require_active_deploy_runtime(session, target_runtime_sid)
                    await _refresh_activity(allow_remote_touch=True)
                    if restore_res.exit_code == 0 and not restore_res.timed_out:
                        restore_json = _parse_last_json_object(restore_res.stdout)
                        if restore_json.get("found") is True:
                            loaded_from_drive_cache = True
                            drive_cached = True
                            raw_fid = restore_json.get("file_id")
                            drive_file_id = str(raw_fid) if raw_fid else None
                    else:
                        logger.warning(
                            "Drive cache restore returned exit=%s; falling back to Hugging Face download.",
                            restore_res.exit_code,
                        )

                if not loaded_from_drive_cache:
                    runtime_sid = _require_active_deploy_runtime(session, target_runtime_sid)
                    hf_token = settings.hf_token.strip()
                    if hf_token:
                        dl_res = await bridge.run_script_with_env(
                            access_token=colab_token,
                            runtime_session_id=runtime_sid,
                            script_path="/content/runtime_scripts/download_model.py",
                            args=[
                                "--repo-id",
                                spec.hf_repo_id,
                                "--filename",
                                spec.gguf_filename,
                                "--dest-dir",
                                "/content/models",
                                "--json",
                            ],
                            env_vars={"HF_TOKEN": hf_token},
                            timeout_seconds=MODEL_DOWNLOAD_TIMEOUT_SECONDS,
                            runtime_endpoint=target_runtime_endpoint,
                        )
                    else:
                        dl_res = await bridge.execute_shell(
                            access_token=colab_token,
                            runtime_session_id=runtime_sid,
                            command=download_cmd,
                            timeout_seconds=MODEL_DOWNLOAD_TIMEOUT_SECONDS,
                            runtime_endpoint=target_runtime_endpoint,
                        )
                    _require_active_deploy_runtime(session, target_runtime_sid)
                    await _refresh_activity(allow_remote_touch=True)
                    if dl_res.exit_code != 0 or dl_res.timed_out:
                        err_detail = _extract_script_error_detail(dl_res)
                        raise HTTPException(
                            status_code=status.HTTP_502_BAD_GATEWAY,
                            detail=f"Model download failed on Colab NVMe: {err_detail}",
                        )

                    if payload.storage_target == "nvme_and_gdrive":
                        drive_token = await ensure_valid_access_token(
                            session=session,
                            settings=settings,
                            store=store,
                        )
                        colab_token = drive_token
                        runtime_sid = _require_active_deploy_runtime(session, target_runtime_sid)
                        store_res = await bridge.run_script_with_env(
                            access_token=colab_token,
                            runtime_session_id=runtime_sid,
                            script_path="/content/runtime_scripts/drive_cache.py",
                            args=[
                                "--mode",
                                "store",
                                "--filename",
                                spec.gguf_filename,
                                "--dest-dir",
                                "/content/models",
                                "--json",
                            ],
                            env_vars={"GOOGLE_DRIVE_ACCESS_TOKEN": drive_token},
                            timeout_seconds=1800,
                            runtime_endpoint=target_runtime_endpoint,
                        )
                        _require_active_deploy_runtime(session, target_runtime_sid)
                        await _refresh_activity(allow_remote_touch=True)
                        if store_res.exit_code == 0 and not store_res.timed_out:
                            store_json = _parse_last_json_object(store_res.stdout)
                            drive_cached = True
                            raw_fid = store_json.get("file_id")
                            drive_file_id = str(raw_fid) if raw_fid else None
                        else:
                            detail_msg = _extract_script_error_detail(
                                store_res,
                                json_keys=("message", "error"),
                            )
                            drive_warning = (
                                f"Uyarı: Model Google Drive önbelleğine kaydedilemedi ({detail_msg}), "
                                "ancak Colab NVMe üzerinden başarıyla başlatıldı."
                            )

                colab_token = await ensure_valid_access_token(
                    session=session,
                    settings=settings,
                    store=store,
                )
                runtime_sid = _require_active_deploy_runtime(session, target_runtime_sid)
                start_res = await bridge.execute_shell(
                    access_token=colab_token,
                    runtime_session_id=runtime_sid,
                    command=start_cmd,
                    timeout_seconds=LLAMA_START_SHELL_TIMEOUT_SECONDS,
                    runtime_endpoint=target_runtime_endpoint,
                )
                _require_active_deploy_runtime(session, target_runtime_sid)
                await _refresh_activity(allow_remote_touch=True)
                if start_res.exit_code != 0 or start_res.timed_out:
                    err_detail = _extract_script_error_detail(start_res)
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail=f"Failed to start isolated llama-server: {err_detail}",
                    )
                start_json = _parse_last_json_object(start_res.stdout)
                raw_ctx = start_json.get("dynamic_ctx")
                if not isinstance(raw_ctx, bool) and isinstance(raw_ctx, (int, float)) and raw_ctx > 0:
                    actual_context_length = int(raw_ctx)
                raw_port = start_json.get("port")
                if not isinstance(raw_port, bool) and isinstance(raw_port, int) and 1 <= raw_port <= 65535:
                    llama_url = f"http://127.0.0.1:{raw_port}"
            except ColabBridgeError as exc:
                _require_active_deploy_runtime(session, target_runtime_sid)
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=str(exc),
                ) from exc

            from urllib.parse import urlparse as _urlparse

            llama_port = _urlparse(llama_url).port or 8080
            healthy = await bridge.check_llama_server_health(llama_url)
            _require_active_deploy_runtime(session, target_runtime_sid)
            if not healthy:
                runtime_sid = _require_active_deploy_runtime(session, target_runtime_sid)
                healthy = await bridge.check_remote_llama_health(
                    access_token=colab_token,
                    runtime_session_id=runtime_sid,
                    runtime_endpoint=target_runtime_endpoint,
                    port=llama_port,
                )
                _require_active_deploy_runtime(session, target_runtime_sid)
            if not healthy:
                if _is_runtime_active_for_deploy(session, target_runtime_sid):
                    try:
                        await bridge.execute_shell(
                            access_token=colab_token,
                            runtime_session_id=target_runtime_sid,
                            command="python3 /content/runtime_scripts/start_llama_server.py --stop --json",
                            timeout_seconds=30,
                            runtime_endpoint=target_runtime_endpoint,
                        )
                    except Exception as stop_exc:
                        logger.warning("Failed to stop unhealthy llama-server on Colab: %s", stop_exc)
                _require_active_deploy_runtime(session, target_runtime_sid)
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=f"llama-server did not pass health check at {llama_url.rstrip('/')}/health.",
                )

            async with lifecycle_lock:
                _require_active_deploy_runtime(session, target_runtime_sid)
                session.active_model_id = spec.id
                session.llama_server_url = llama_url
                session.llama_server_healthy = True
                session.last_remote_llama_health_ts = time.time()
                session.last_activity_ts = time.time()
                session.warning_active = False
                if session.runtime_state == "warning_25m":
                    session.runtime_state = "running"
        finally:
            keepalive_stop.set()
            keepalive_task.cancel()
            try:
                await keepalive_task
            except asyncio.CancelledError:
                pass

        if loaded_from_drive_cache:
            message = f"Deployed {spec.name} from Google Drive cache onto local NVMe ({llama_url})."
        elif drive_cached:
            message = (
                f"Deployed {spec.name} on isolated llama-server ({llama_url}) and cached to Google Drive."
            )
        elif drive_warning:
            message = f"Deployed {spec.name} on isolated llama-server ({llama_url}). {drive_warning}"
        else:
            message = f"Deployed {spec.name} on isolated llama-server ({llama_url})."

        return ModelDeployResponse(
            ok=True,
            model_id=spec.id,
            model_path=model_path,
            llama_server_url=llama_url,
            context_length=actual_context_length,
            healthy=True,
            message=message,
            storage_target=payload.storage_target,
            loaded_from_drive_cache=loaded_from_drive_cache,
            drive_cached=drive_cached,
            drive_file_id=drive_file_id,
        )
