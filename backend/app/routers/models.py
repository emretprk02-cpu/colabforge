from __future__ import annotations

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


def _parse_last_json_object(stdout_text: str) -> dict[str, Any]:
    for line in reversed(stdout_text.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    return {}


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

    if session.gpu is None or not session.runtime_session_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="No active Colab GPU runtime detected. Start a GPU runtime before deploying a model.",
        )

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
    evaluation = evaluate_model_entry(spec, session.gpu.vram_total_gb)
    if not evaluation.compatible or scaled_required_vram > session.gpu.vram_total_gb:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=evaluation.locked_reason
            or (
                f"Model '{spec.id}' at ctx={context_length} requires {scaled_required_vram:.2f} GB VRAM, "
                f"exceeding available {session.gpu.vram_total_gb:.2f} GB."
            ),
        )

    model_path = f"/content/models/{spec.gguf_filename}"
    llama_url = session.llama_server_url or settings.llama_server_base_url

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
        f"--ctx-size {int(context_length)} --json"
    )
    actual_context_length = context_length

    try:
        if payload.storage_target == "nvme_and_gdrive" and drive_token:
            restore_res = await bridge.run_script_with_env(
                access_token=colab_token,
                runtime_session_id=session.runtime_session_id,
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
                runtime_endpoint=session.runtime_endpoint,
            )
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
            hf_token = settings.hf_token.strip()
            if hf_token:
                dl_res = await bridge.run_script_with_env(
                    access_token=colab_token,
                    runtime_session_id=session.runtime_session_id,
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
                    timeout_seconds=300,
                    runtime_endpoint=session.runtime_endpoint,
                )
            else:
                dl_res = await bridge.execute_shell(
                    access_token=colab_token,
                    runtime_session_id=session.runtime_session_id,
                    command=download_cmd,
                    timeout_seconds=300,
                    runtime_endpoint=session.runtime_endpoint,
                )
            if dl_res.exit_code != 0 or dl_res.timed_out:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=f"Model download failed on Colab NVMe: {dl_res.stderr or dl_res.stdout}",
                )

            if payload.storage_target == "nvme_and_gdrive":
                drive_token = await ensure_valid_access_token(
                    session=session,
                    settings=settings,
                    store=store,
                )
                colab_token = drive_token
                store_res = await bridge.run_script_with_env(
                    access_token=colab_token,
                    runtime_session_id=session.runtime_session_id,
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
                    runtime_endpoint=session.runtime_endpoint,
                )
                if store_res.exit_code == 0 and not store_res.timed_out:
                    store_json = _parse_last_json_object(store_res.stdout)
                    drive_cached = True
                    raw_fid = store_json.get("file_id")
                    drive_file_id = str(raw_fid) if raw_fid else None
                else:
                    err_json = _parse_last_json_object(store_res.stdout)
                    detail_msg = (
                        str(err_json.get("message") or "").strip()
                        or store_res.stderr.strip()
                        or store_res.stdout.strip()
                        or f"exit code {store_res.exit_code}"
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
        start_res = await bridge.execute_shell(
            access_token=colab_token,
            runtime_session_id=session.runtime_session_id,
            command=start_cmd,
            timeout_seconds=180,
            runtime_endpoint=session.runtime_endpoint,
        )
        if start_res.exit_code != 0 or start_res.timed_out:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Failed to start isolated llama-server: {start_res.stderr or start_res.stdout}",
            )
        start_json = _parse_last_json_object(start_res.stdout)
        raw_ctx = start_json.get("dynamic_ctx")
        if isinstance(raw_ctx, (int, float)) and raw_ctx > 0:
            actual_context_length = int(raw_ctx)
    except ColabBridgeError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc

    healthy = await bridge.check_llama_server_health(llama_url)
    if not healthy and session.runtime_session_id:
        healthy = await bridge.check_remote_llama_health(
            access_token=colab_token,
            runtime_session_id=session.runtime_session_id,
            runtime_endpoint=session.runtime_endpoint,
        )
    if not healthy:
        try:
            await bridge.execute_shell(
                access_token=colab_token,
                runtime_session_id=session.runtime_session_id,
                command="python3 /content/runtime_scripts/start_llama_server.py --stop --json",
                timeout_seconds=30,
                runtime_endpoint=session.runtime_endpoint,
            )
        except Exception as stop_exc:
            logger.warning("Failed to stop unhealthy llama-server on Colab: %s", stop_exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"llama-server did not pass health check at {llama_url.rstrip('/')}/health.",
        )

    session.active_model_id = spec.id
    session.llama_server_healthy = True
    session.last_activity_ts = time.time()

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
