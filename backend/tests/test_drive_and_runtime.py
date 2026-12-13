from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.main import create_app
from app.routers.drive import get_drive_service
from app.schemas.auth import UserProfile
from app.services.colab_bridge import (
    ColabBridge,
    get_colab_bridge,
    parse_meminfo_total_gb,
    parse_nvidia_smi_output,
    parse_runtime_specs_response,
    parse_subscription_response,
    validate_accelerator,
    validate_runtime_name,
)
from app.services.drive_service import DriveService
from app.services.session_store import SessionStore, get_session_store
from app.services.ws_manager import WebSocketManager, get_ws_manager


def test_parse_nvidia_smi_output_real_hardware_tiers() -> None:
    t4 = parse_nvidia_smi_output("Tesla T4, 15360, 14848\n")
    assert t4.name == "Tesla T4"
    assert t4.vram_total_mb == 15360
    assert t4.vram_total_gb == 15.0
    assert t4.vram_free_gb == 14.5
    assert t4.vram_used_gb == 0.5
    assert t4.vram_tier == "16GB_CLASS"

    l4 = parse_nvidia_smi_output("NVIDIA L4, 23034, 22450")
    assert l4.name == "NVIDIA L4"
    assert l4.vram_total_gb == 22.49
    assert l4.vram_tier == "24GB_CLASS"

    a100_40 = parse_nvidia_smi_output("NVIDIA A100-SXM4-40GB, 40960, 40500")
    assert a100_40.vram_total_gb == 40.0
    assert a100_40.vram_tier == "40GB_CLASS"

    a100_80 = parse_nvidia_smi_output("NVIDIA A100-SXM4-80GB, 81920, 80000")
    assert a100_80.vram_total_gb == 80.0
    assert a100_80.vram_tier == "80GB_CLASS"

    with pytest.raises(ValueError):
        parse_nvidia_smi_output("")

    with pytest.raises(ValueError):
        parse_nvidia_smi_output("NVIDIA L4, invalid")


def test_drive_list_and_notebook_content_endpoints() -> None:
    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
    )
    store = SessionStore()
    session = store.create_session(
        user=UserProfile(id="u1", email="u1@example.com", name="User One"),
        access_token="ya29.drive-token",
    )

    sample_ipynb = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {"kernelspec": {"name": "python3"}},
        "cells": [
            {
                "id": "c1",
                "cell_type": "markdown",
                "source": ["# Training Notebook\n", "Using real Colab GPU."],
            },
            {
                "id": "c2",
                "cell_type": "code",
                "source": ["import torch\n", "print(torch.cuda.get_device_name(0))"],
                "execution_count": 1,
                "outputs": [{"output_type": "stream", "name": "stdout", "text": ["NVIDIA L4\n"]}],
            },
        ],
    }

    def drive_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "Bearer ya29.drive-token"
        if request.url.path == "/drive/v3/files":
            assert "application/vnd.google.colaboratory" in request.url.params.get("q", "")
            assert ".ipynb" in request.url.params.get("q", "")
            assert "files(id, name, modifiedTime, mimeType)" == request.url.params.get("fields")
            return httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "id": "nb_123456",
                            "name": "train_qwen.ipynb",
                            "modifiedTime": "2026-12-05T10:00:00Z",
                            "mimeType": "application/vnd.google.colaboratory",
                        }
                    ]
                },
            )
        if request.url.path == "/drive/v3/files/nb_123456":
            if request.url.params.get("alt") == "media":
                return httpx.Response(200, json=sample_ipynb)
            return httpx.Response(
                200,
                json={
                    "id": "nb_123456",
                    "name": "train_qwen.ipynb",
                    "modifiedTime": "2026-12-05T10:00:00Z",
                    "mimeType": "application/vnd.google.colaboratory",
                },
            )
        return httpx.Response(404)

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(drive_handler))
    drive_service = DriveService(http_client=async_client)

    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_drive_service] = lambda: drive_service

    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    list_resp = client.get("/drive/notebooks")
    assert list_resp.status_code == 200
    body = list_resp.json()
    assert body["total"] == 1
    assert body["notebooks"][0]["id"] == "nb_123456"

    content_resp = client.get("/drive/notebooks/nb_123456")
    assert content_resp.status_code == 200
    nb = content_resp.json()
    assert nb["name"] == "train_qwen.ipynb"
    assert len(nb["cells"]) == 2
    assert nb["cells"][0]["cell_type"] == "markdown"
    assert "torch.cuda.get_device_name(0)" in nb["cells"][1]["source"]

    invalid_id = client.get("/drive/notebooks/bad..id")
    assert invalid_id.status_code == 400


def test_drive_refreshes_expired_token_via_central_auth_proxy() -> None:
    settings = Settings(
        auth_proxy_url="https://auth.colab-agent.workers.dev",
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
    )
    store = SessionStore(secret_key=settings.session_secret_key)
    session = store.create_session(
        user=UserProfile(id="u-exp", email="exp@example.com", name="Expired User"),
        access_token="ya29.expired-token",
        refresh_token="1//proxy-refresh-tok",
        expires_in=-10,
    )

    called_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called_urls.append(str(request.url))
        if str(request.url) == "https://auth.colab-agent.workers.dev/auth/refresh":
            body = json.loads(request.content.decode("utf-8"))
            assert body == {"refresh_token": "1//proxy-refresh-tok"}
            return httpx.Response(
                200,
                json={"access_token": "ya29.fresh-proxy-token", "expires_in": 3600},
            )
        if request.url.path == "/drive/v3/files":
            assert request.headers.get("Authorization") == "Bearer ya29.fresh-proxy-token"
            return httpx.Response(200, json={"files": []})
        return httpx.Response(404)

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    drive_service = DriveService(http_client=async_client)

    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_drive_service] = lambda: drive_service

    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    resp = client.get("/drive/notebooks")
    assert resp.status_code == 200
    assert resp.json()["total"] == 0
    assert "https://auth.colab-agent.workers.dev/auth/refresh" in called_urls
    assert session.get_access_token() == "ya29.fresh-proxy-token"


def test_runtime_lifecycle_and_watchdog_idle_signal_broadcast() -> None:
    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
        watchdog_shared_secret="watchdog-secret-xyz",
        llama_server_base_url="http://127.0.0.1:8080",
    )
    store = SessionStore()
    ws_manager = WebSocketManager()
    session = store.create_session(
        user=UserProfile(id="u2", email="u2@example.com", name="User Two"),
        access_token="ya29.colab-token",
    )

    mcp_calls: list[str] = []
    captured_args: dict[str, list[dict[str, object]]] = {}

    def transport_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "http://127.0.0.1:8080/health":
            return httpx.Response(200, json={"status": "ok"})
        if str(request.url) == "https://colaboratory.googleapis.com/mcp":
            assert "text/event-stream" in request.headers.get("Accept", "")
            body = json.loads(request.content.decode("utf-8"))
            tool_name = body["params"]["name"]
            args = body["params"]["arguments"]
            mcp_calls.append(tool_name)
            captured_args.setdefault(tool_name, []).append(args)

            if tool_name == "list_runtimes":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {"runtimes": []},
                    },
                )
            if tool_name == "list_runtime_specs":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "runtimeSpecs": [
                                {
                                    "key": {
                                        "variant": "VARIANT_GPU",
                                        "accelerator": "T4",
                                        "shape": "SHAPE_STANDARD",
                                    },
                                    "eligible": True,
                                },
                                {
                                    "key": {
                                        "variant": "VARIANT_GPU",
                                        "accelerator": "L4",
                                        "shape": "SHAPE_STANDARD",
                                    },
                                    "eligible": True,
                                },
                            ]
                        },
                    },
                )
            if tool_name == "create_runtime":
                assert args["requestId"]
                assert args["runtime"]["runtimeSpec"]["variant"] == "VARIANT_GPU"
                assert args["runtime"]["runtimeSpec"]["accelerator"] == "L4"
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "name": "runtimes/rt-l4-001",
                            "runtimeSpec": args["runtime"]["runtimeSpec"],
                        },
                    },
                )
            if tool_name == "create_session":
                assert args["parent"] == "runtimes/rt-l4-001"
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {"name": "runtimes/rt-l4-001/sessions/sess-01"},
                    },
                )
            if tool_name == "execute_code":
                assert args["session"] == "runtimes/rt-l4-001/sessions/sess-01"
                assert args["executionId"]
                code = args.get("code", "")
                if "nvidia-smi" in code:
                    return httpx.Response(
                        200,
                        json={
                            "jsonrpc": "2.0",
                            "id": body["id"],
                            "result": {
                                "stdout": "NVIDIA L4, 23034, 22450\n",
                                "stderr": "",
                                "session": "runtimes/rt-l4-001/sessions/sess-01",
                            },
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "stdout": "ok",
                            "stderr": "",
                            "session": "runtimes/rt-l4-001/sessions/sess-01",
                        },
                    },
                )
            if tool_name == "delete_runtime":
                assert args == {"name": "runtimes/rt-l4-001", "allowMissing": True}
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": body["id"], "result": {}},
                )
        return httpx.Response(404)

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(transport_handler))
    bridge = ColabBridge(settings=settings, http_client=async_client)

    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_colab_bridge] = lambda: bridge
    app.dependency_overrides[get_ws_manager] = lambda: ws_manager

    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    start_resp = client.post("/runtime/start", json={"notebook_id": "nb_123456"})
    assert start_resp.status_code == 200
    rt = start_resp.json()
    assert rt["state"] == "running"
    assert rt["gpu"]["name"] == "NVIDIA L4"
    assert rt["gpu"]["vram_tier"] == "24GB_CLASS"
    assert rt["llama_server_healthy"] is True

    # Unauthorized watchdog signal must be rejected
    bad_sig = client.post(
        "/runtime/idle-signal",
        json={"event": "idle_warning_25m", "idle_seconds": 1500, "remaining_seconds": 300},
        headers={"X-Watchdog-Secret": "wrong-secret"},
    )
    assert bad_sig.status_code == 401

    # Connect WebSocket client and verify 25m warning + 30m auto-close broadcasts
    with client.websocket_connect("/ws/agent") as ws:
        warn_resp = client.post(
            "/runtime/idle-signal",
            json={
                "event": "idle_warning_25m",
                "idle_seconds": 1500,
                "remaining_seconds": 300,
            },
            headers={"X-Watchdog-Secret": "watchdog-secret-xyz"},
        )
        assert warn_resp.status_code == 200
        assert warn_resp.json()["broadcasted_clients"] == 1
        ws_warn = ws.receive_json()
        assert ws_warn["type"] == "idle_warning_25m"
        assert ws_warn["remaining_seconds"] == 300

        # Heartbeat clears warning_25m back to running
        hb_resp = client.post("/runtime/heartbeat", json={"source": "extend_button"})
        assert hb_resp.status_code == 200
        assert hb_resp.json()["remaining_seconds"] == 1800
        ws_metrics = ws.receive_json()
        assert ws_metrics["type"] == "runtime_metrics"

        # 30-minute auto-close signal
        close_resp = client.post(
            "/runtime/idle-signal",
            json={
                "event": "runtime_auto_closed",
                "idle_seconds": 1800,
                "remaining_seconds": 0,
                "saved_notebook_path": "/content/workspace/autosave.ipynb",
                "saved_log_path": "/content/workspace/watchdog.log",
            },
            headers={"Authorization": "Bearer watchdog-secret-xyz"},
        )
        assert close_resp.status_code == 200
        assert close_resp.json()["broadcasted_clients"] == 1
        ws_close = ws.receive_json()
        assert ws_close["type"] == "runtime_auto_closed"
        assert ws_close["saved_notebook_path"] == "/content/workspace/autosave.ipynb"

    status_after = client.get("/runtime/status")
    assert status_after.status_code == 200
    assert status_after.json()["state"] == "auto_closed"

    stop_resp = client.post("/runtime/stop")
    assert stop_resp.status_code == 200
    assert stop_resp.json()["state"] == "disconnected"
    assert "list_runtimes" in mcp_calls
    assert "list_runtime_specs" in mcp_calls
    assert "create_runtime" in mcp_calls
    assert "create_session" in mcp_calls
    assert "execute_code" in mcp_calls


@pytest.mark.asyncio
async def test_colab_mcp_reuses_active_gpu_runtime_parses_sse_and_handles_execution_error() -> None:
    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
    )
    mcp_calls: list[str] = []

    def sse_jsonrpc(req_id: str, result_obj: dict[str, object]) -> httpx.Response:
        frame = (
            "event: message\n"
            f"data: {json.dumps({'jsonrpc': '2.0', 'id': req_id, 'result': result_obj})}\n\n"
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=frame.encode("utf-8"),
        )

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://colaboratory.googleapis.com/mcp"
        body = json.loads(request.content.decode("utf-8"))
        tool = body["params"]["name"]
        args = body["params"]["arguments"]
        mcp_calls.append(tool)

        if tool == "list_runtimes":
            return sse_jsonrpc(
                body["id"],
                {
                    "runtimes": [
                        {
                            "name": "runtimes/existing-t4",
                            "runtimeSpec": {
                                "variant": "VARIANT_GPU",
                                "accelerator": "T4",
                                "shape": "SHAPE_STANDARD",
                            },
                        }
                    ]
                },
            )
        if tool == "create_session":
            assert args == {"parent": "runtimes/existing-t4"}
            return sse_jsonrpc(
                body["id"],
                {"name": "runtimes/existing-t4/sessions/sess-reuse"},
            )
        if tool == "execute_code":
            code = args.get("code", "")
            if "nvidia-smi" in code:
                assert args["session"] == "runtimes/existing-t4/sessions/sess-reuse"
                return sse_jsonrpc(
                    body["id"],
                    {"stdout": "Tesla T4, 15360, 15000\n", "stderr": ""},
                )
            if "1 / 0" in code:
                assert args["runtime"] == "runtimes/existing-t4"
                assert "session" not in args
                return sse_jsonrpc(
                    body["id"],
                    {
                        "stdout": "",
                        "stderr": "",
                        "executionError": {
                            "name": "ZeroDivisionError",
                            "value": "division by zero",
                            "traceback": ["ZeroDivisionError: division by zero"],
                        },
                    },
                )
            return sse_jsonrpc(body["id"], {"stdout": "ok", "stderr": ""})
        if tool == "delete_runtime":
            assert args == {"name": "runtimes/existing-t4", "allowMissing": True}
            return sse_jsonrpc(body["id"], {})
        return httpx.Response(404)

    bridge = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    started = await bridge.start_runtime(access_token="ya29.tok")
    assert started.runtime_session_id == "runtimes/existing-t4/sessions/sess-reuse"
    assert started.gpu.name == "Tesla T4"
    assert "create_runtime" not in mcp_calls
    assert "list_runtime_specs" not in mcp_calls

    # Test runtime-level execute_code (no /sessions/) and executionError normalization
    err_res = await bridge.execute_code(
        access_token="ya29.tok",
        runtime_session_id="runtimes/existing-t4",
        code="1 / 0",
    )
    assert err_res.status == "error"
    assert err_res.exit_code == 1
    assert "ZeroDivisionError" in err_res.stderr

    # Test stop_runtime strips /sessions/... and calls delete_runtime
    await bridge.stop_runtime(
        access_token="ya29.tok",
        runtime_session_id=started.runtime_session_id,
    )
    assert "delete_runtime" in mcp_calls


@pytest.mark.asyncio
async def test_bootstrap_runtime_scripts_uploads_real_scripts_and_spawns_watchdog_via_env() -> None:
    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
        watchdog_shared_secret="real-watchdog-secret-42",
    )
    dispatched_codes: list[str] = []

    def mcp_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://colaboratory.googleapis.com/mcp":
            body = json.loads(request.content.decode("utf-8"))
            if body["params"]["name"] == "execute_code":
                dispatched_codes.append(body["params"]["arguments"]["code"])
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"stdout": '{"ok": true}', "stderr": "", "exit_code": 0},
                },
            )
        return httpx.Response(404)

    bridge = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(mcp_handler)),
    )

    # 1) Valid watchdog secret + non-loopback callback URL -> uploads scripts, spawns watchdog via env, purges In/_ih
    res = await bridge.bootstrap_runtime_scripts(
        access_token="ya29.tok",
        runtime_session_id="rt-boot-1",
        backend_callback_url="https://backend.example.com",
        watchdog_secret="real-watchdog-secret-42",
    )
    assert res.status == "ok"
    assert len(dispatched_codes) == 1
    code = dispatched_codes[0]
    assert "download_model.py" in code
    assert "start_llama_server.py" in code
    assert "watchdog_daemon.py" in code
    assert "0o755" in code
    assert "os.replace(_tmp, _dst)" in code
    assert "'--spawn'" in code
    assert "'--restart'" in code
    assert "'--backend-url'" in code
    assert "WATCHDOG_SHARED_SECRET" in code
    assert "'_ih'" in code
    assert "--watchdog-secret" not in code

    # 2) Loopback callback URL or placeholder secret -> STILL spawns watchdog_daemon.py --spawn --restart
    #    WITHOUT passing --backend-url or WATCHDOG_SHARED_SECRET
    res_loopback = await bridge.bootstrap_runtime_scripts(
        access_token="ya29.tok",
        runtime_session_id="rt-boot-1",
        backend_callback_url="http://localhost:8000",
        watchdog_secret="real-watchdog-secret-42",
    )
    assert res_loopback.status == "ok"
    assert len(dispatched_codes) == 2
    assert "'--spawn'" in dispatched_codes[1]
    assert "'--restart'" in dispatched_codes[1]
    assert "--backend-url" not in dispatched_codes[1]
    assert "WATCHDOG_SHARED_SECRET" not in dispatched_codes[1]

    res_no_wd = await bridge.bootstrap_runtime_scripts(
        access_token="ya29.tok",
        runtime_session_id="rt-boot-1",
        backend_callback_url="https://backend.example.com",
        watchdog_secret="replace-with-watchdog-shared-secret",
    )
    assert res_no_wd.status == "ok"
    assert len(dispatched_codes) == 3
    assert "'--spawn'" in dispatched_codes[2]
    assert "'--restart'" in dispatched_codes[2]
    assert "--backend-url" not in dispatched_codes[2]
    assert "WATCHDOG_SHARED_SECRET" not in dispatched_codes[2]
    assert "download_model.py" in dispatched_codes[2]


def test_runtime_specs_endpoint_and_explicit_gpu_shape_selection() -> None:
    assert validate_accelerator("a100") == "A100"
    assert validate_accelerator("T4") == "T4"
    assert validate_accelerator(None) is None
    with pytest.raises(ValueError):
        validate_accelerator("A100;rm -rf")

    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
        llama_server_base_url="http://127.0.0.1:8080",
    )
    store = SessionStore()
    ws_manager = WebSocketManager()
    session = store.create_session(
        user=UserProfile(id="u-spec", email="spec@example.com", name="Spec User"),
        access_token="ya29.spec-token",
    )

    created_specs: list[dict[str, object]] = []
    deleted_names: list[str] = []
    active_t4_present = True

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active_t4_present
        if str(request.url) == "http://127.0.0.1:8080/health":
            return httpx.Response(200, json={"status": "ok"})
        if str(request.url) == "https://colaboratory.googleapis.com/mcp":
            body = json.loads(request.content.decode("utf-8"))
            tool = body["params"]["name"]
            args = body["params"]["arguments"]

            if tool == "list_runtime_specs":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "runtimeSpecs": [
                                {
                                    "key": {
                                        "variant": "VARIANT_CPU",
                                        "accelerator": "NONE",
                                        "shape": "SHAPE_STANDARD",
                                    },
                                    "eligible": True,
                                },
                                {
                                    "key": {
                                        "variant": "VARIANT_GPU",
                                        "accelerator": "T4",
                                        "shape": "SHAPE_STANDARD",
                                    },
                                    "eligible": True,
                                },
                                {
                                    "key": {
                                        "variant": "VARIANT_GPU",
                                        "accelerator": "L4",
                                        "shape": "SHAPE_STANDARD",
                                    },
                                    "eligible": True,
                                },
                                {
                                    "key": {
                                        "variant": "VARIANT_GPU",
                                        "accelerator": "A100",
                                        "shape": "SHAPE_HIGHMEM",
                                    },
                                    "eligible": True,
                                },
                            ]
                        },
                    },
                )
            if tool == "list_runtimes":
                runtimes = (
                    [
                        {
                            "name": "runtimes/active-t4",
                            "runtimeSpec": {
                                "variant": "VARIANT_GPU",
                                "accelerator": "T4",
                                "shape": "SHAPE_STANDARD",
                            },
                        }
                    ]
                    if active_t4_present
                    else []
                )
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {"runtimes": runtimes},
                    },
                )
            if tool == "delete_runtime":
                deleted_names.append(str(args["name"]))
                if args["name"] == "runtimes/active-t4":
                    active_t4_present = False
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": body["id"], "result": {}},
                )
            if tool == "create_runtime":
                spec = args["runtime"]["runtimeSpec"]
                created_specs.append(spec)
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {"name": "runtimes/new-a100-hm", "runtimeSpec": spec},
                    },
                )
            if tool == "create_session":
                assert args["parent"] == "runtimes/new-a100-hm"
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {"name": "runtimes/new-a100-hm/sessions/s1"},
                    },
                )
            if tool == "execute_code":
                code = args.get("code", "")
                if "nvidia-smi" in code:
                    return httpx.Response(
                        200,
                        json={
                            "jsonrpc": "2.0",
                            "id": body["id"],
                            "result": {
                                "stdout": "NVIDIA A100-SXM4-40GB, 40960, 40400\n",
                                "stderr": "",
                            },
                        },
                    )
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": "ok"}},
                )
        return httpx.Response(404)

    bridge = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_colab_bridge] = lambda: bridge
    app.dependency_overrides[get_ws_manager] = lambda: ws_manager

    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    specs_resp = client.get("/runtime/specs")
    assert specs_resp.status_code == 200
    specs_body = specs_resp.json()
    assert specs_body["default_accelerator"] == "L4"
    assert specs_body["default_shape"] == "SHAPE_STANDARD"
    labels = [s["label"] for s in specs_body["specs"]]
    assert "NVIDIA L4 · Standard (VRAM ~22.5 GB · RAM ~53 GB)" in labels
    assert "NVIDIA A100 · High-RAM (VRAM ~40 GB · RAM ~83.5 GB)" in labels
    assert specs_body["specs"][0]["expected_vram_gb"] == 22.5
    assert specs_body["specs"][0]["expected_ram_gb"] == 53.0
    assert specs_body["specs"][0]["variant"] == "VARIANT_GPU"

    # Unknown accelerator/shape falls back cleanly without GB parentheses
    unknown_parsed = parse_runtime_specs_response(
        {"runtimeSpecs": [{"eligible": True, "key": {"variant": "VARIANT_GPU", "accelerator": "B200", "shape": "SHAPE_STANDARD"}}]}
    )
    assert unknown_parsed.specs[0].expected_vram_gb is None
    assert unknown_parsed.specs[0].expected_ram_gb is None
    assert unknown_parsed.specs[0].label == "NVIDIA B200 · Standard"

    # Invalid accelerator rejected with HTTP 400
    bad_acc = client.post("/runtime/start", json={"accelerator": "BAD$ACC"})
    assert bad_acc.status_code == 400

    # Active external T4 blocks start until user confirms terminate_external_runtimes=True
    guard_resp = client.post(
        "/runtime/start",
        json={"accelerator": "A100", "shape": "SHAPE_HIGHMEM"},
    )
    assert guard_resp.status_code == 409
    assert guard_resp.json()["detail"]["code"] == "EXTERNAL_RUNTIMES_ACTIVE"
    assert deleted_names == []

    # Confirmed termination closes external T4 and provisions A100 High-RAM
    start_resp = client.post(
        "/runtime/start",
        json={
            "accelerator": "A100",
            "shape": "SHAPE_HIGHMEM",
            "terminate_external_runtimes": True,
        },
    )
    assert start_resp.status_code == 200
    assert deleted_names == ["runtimes/active-t4"]
    assert start_resp.json()["gpu"]["name"] == "NVIDIA A100-SXM4-40GB"
    assert start_resp.json()["gpu"]["vram_tier"] == "40GB_CLASS"
    assert created_specs == [
        {
            "variant": "VARIANT_GPU",
            "accelerator": "A100",
            "shape": "SHAPE_HIGHMEM",
        }
    ]


def test_colab_precondition_fallback_409_deadline_and_resource_exhausted(monkeypatch) -> None:
    import app.services.colab_bridge as cb_mod

    monkeypatch.setattr(cb_mod.shutil, "which", lambda _bin: None)
    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
    )
    store = SessionStore()
    session = store.create_session(
        user=UserProfile(id="u-res", email="res@example.com", name="Res User"),
        access_token="ya29.resilience",
    )
    ws_manager = WebSocketManager()

    # 1) Explicit L4 hitting Precondition check failed must NOT fall back to T4 (HTTP 409),
    #    whereas automatic selection (accelerator=None, variant=None) falls back to T4 + reads /proc/meminfo
    tried_on_fallback: list[str] = []

    def fallback_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) != "https://colaboratory.googleapis.com/mcp":
            return httpx.Response(404)
        body = json.loads(request.content.decode("utf-8"))
        tool = body["params"]["name"]
        args = body["params"].get("arguments", {})
        if tool == "list_runtimes":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"runtimes": []}})
        if tool == "list_runtime_specs":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "runtimeSpecs": [
                            {"eligible": True, "key": {"variant": "VARIANT_GPU", "accelerator": "L4", "shape": "SHAPE_STANDARD"}},
                            {"eligible": True, "key": {"variant": "VARIANT_GPU", "accelerator": "T4", "shape": "SHAPE_STANDARD"}},
                        ]
                    },
                },
            )
        if tool == "create_runtime":
            acc = args["runtime"]["runtimeSpec"]["accelerator"]
            tried_on_fallback.append(acc)
            if acc == "L4":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {"isError": True, "content": [{"type": "text", "text": "Precondition check failed."}]},
                    },
                )
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"name": "runtimes/t4-fb"}})
        if tool == "create_session":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"name": "runtimes/t4-fb/sessions/s1"}})
        if tool == "execute_code":
            code = args.get("code", "")
            if "nvidia-smi" in code:
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": "Tesla T4, 15360, 14900\n"}})
            if "/proc/meminfo" in code:
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": "MemTotal:       13312000 kB\n"}})
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": "ok"}})
        if tool == "delete_runtime":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        return httpx.Response(404)

    async def no_sleep(_secs: float) -> None:
        return None

    bridge_fb = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(fallback_handler)),
        sleep_fn=no_sleep,
    )
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_colab_bridge] = lambda: bridge_fb
    app.dependency_overrides[get_ws_manager] = lambda: ws_manager
    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    strict_resp = client.post("/runtime/start", json={"accelerator": "L4", "shape": "SHAPE_STANDARD"})
    assert strict_resp.status_code == 409
    assert tried_on_fallback == ["L4"]
    strict_detail = strict_resp.json()["detail"]
    assert "NVIDIA L4" in strict_detail
    assert "otomatik olarak başka bir GPU'ya (ör. T4) geçilmedi" in strict_detail

    tried_on_fallback.clear()
    fb_resp = client.post("/runtime/start", json={})
    assert fb_resp.status_code == 200
    assert tried_on_fallback == ["L4", "T4"]
    fb_body = fb_resp.json()
    assert fb_body["gpu"]["name"] == "Tesla T4"
    assert fb_body["system_ram_total_gb"] == parse_meminfo_total_gb("MemTotal:       13312000 kB")

    stop_resp = client.post("/runtime/stop")
    assert stop_resp.status_code == 200
    assert client.get("/runtime/status").json()["system_ram_total_gb"] is None

    # 2) All eligible specs fail FAILED_PRECONDITION under automatic selection -> HTTP 409 Turkish guidance, NO local colab CLI noise
    def all_fail_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        tool = body["params"]["name"]
        if tool == "list_runtimes":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"runtimes": []}})
        if tool == "list_runtime_specs":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "runtimeSpecs": [
                            {"eligible": True, "key": {"variant": "VARIANT_GPU", "accelerator": "L4", "shape": "SHAPE_STANDARD"}},
                            {"eligible": True, "key": {"variant": "VARIANT_GPU", "accelerator": "T4", "shape": "SHAPE_STANDARD"}},
                        ]
                    },
                },
            )
        if tool == "create_runtime":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"isError": True, "content": [{"type": "text", "text": "Precondition check failed."}]}},
            )
        return httpx.Response(404)

    bridge_fail = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(all_fail_handler)),
        sleep_fn=no_sleep,
    )
    app.dependency_overrides[get_colab_bridge] = lambda: bridge_fail
    fail_resp = client.post("/runtime/start", json={})
    assert fail_resp.status_code == 409
    detail = fail_resp.json()["detail"]
    assert "Google Colab şu an hesabına GPU atayamadı" in detail
    assert "L4 (Standard)" in detail and "T4 (Standard)" in detail
    assert "is not installed in PATH" not in detail

    # 3) DEADLINE_EXCEEDED retries with SAME requestId
    seen_request_ids: list[str] = []

    def deadline_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        tool = body["params"]["name"]
        args = body["params"].get("arguments", {})
        if tool == "list_runtimes":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"runtimes": []}})
        if tool == "list_runtime_specs":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"runtimeSpecs": [{"eligible": True, "key": {"variant": "VARIANT_GPU", "accelerator": "T4", "shape": "SHAPE_STANDARD"}}]}})
        if tool == "create_runtime":
            seen_request_ids.append(args["requestId"])
            if len(seen_request_ids) == 1:
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"isError": True, "content": [{"type": "text", "text": "DEADLINE_EXCEEDED"}]}})
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"name": "runtimes/t4-dl"}})
        if tool == "create_session":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"name": "runtimes/t4-dl/sessions/s1"}})
        if tool == "execute_code":
            code = args.get("code", "")
            if "nvidia-smi" in code:
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": "Tesla T4, 15360, 14900\n"}})
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": "ok"}})
        return httpx.Response(404)

    bridge_dl = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(deadline_handler)),
        sleep_fn=no_sleep,
    )
    app.dependency_overrides[get_colab_bridge] = lambda: bridge_dl
    dl_resp = client.post("/runtime/start", json={})
    assert dl_resp.status_code == 200
    assert len(seen_request_ids) == 2
    assert seen_request_ids[0] == seen_request_ids[1]

    # 4) RESOURCE_EXHAUSTED retries with sleep_fn and returns HTTP 429 if exhausted
    sleep_delays: list[float] = []

    async def record_sleep(secs: float) -> None:
        sleep_delays.append(secs)

    def rate_limit_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        tool = body["params"]["name"]
        if tool == "list_runtimes":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"runtimes": []}})
        if tool == "list_runtime_specs":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"runtimeSpecs": [{"eligible": True, "key": {"variant": "VARIANT_GPU", "accelerator": "T4", "shape": "SHAPE_STANDARD"}}]}})
        if tool == "create_runtime":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"isError": True, "content": [{"type": "text", "text": "RESOURCE_EXHAUSTED"}]}})
        return httpx.Response(404)

    bridge_rl = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(rate_limit_handler)),
        sleep_fn=record_sleep,
    )
    app.dependency_overrides[get_colab_bridge] = lambda: bridge_rl
    rl_resp = client.post("/runtime/start", json={})
    assert rl_resp.status_code == 429
    assert sleep_delays == [2.0, 4.0]
    assert "istek sınırına ulaşıldı" in rl_resp.json()["detail"]


@pytest.mark.asyncio
async def test_drive_pagination_size_cap_and_scoped_watchdog_idle_monitor() -> None:
    import time

    from app.main import check_idle_sessions_once

    settings = Settings(
        auth_proxy_url="https://auth.colab-agent.workers.dev",
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
        watchdog_shared_secret="wd-secret-scope",
        watchdog_warning_seconds=1500,
        watchdog_shutdown_seconds=1800,
    )
    store = SessionStore(secret_key=settings.session_secret_key)
    ws_manager = WebSocketManager()

    # 1) Drive pagination (nextPageToken), >25MB size cap (413), non-dict metadata guard
    def drive_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/drive/v3/files":
            page_token = request.url.params.get("pageToken")
            if not page_token:
                return httpx.Response(
                    200,
                    json={
                        "nextPageToken": "page-2",
                        "files": [
                            {"id": "nb_p1", "name": "p1.ipynb", "modifiedTime": "2026-01-01T00:00:00Z", "mimeType": "application/vnd.google.colaboratory"},
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "files": [
                        {"id": "nb_p2", "name": "p2.ipynb", "modifiedTime": "2026-01-02T00:00:00Z", "mimeType": "application/vnd.google.colaboratory"},
                    ]
                },
            )
        if request.url.path == "/drive/v3/files/nb_huge":
            return httpx.Response(
                200,
                json={"id": "nb_huge", "name": "huge.ipynb", "size": str(30 * 1024 * 1024)},
            )
        if request.url.path == "/drive/v3/files/nb_weird_meta":
            if request.url.params.get("alt") == "media":
                return httpx.Response(
                    200,
                    json={"cells": [{"cell_type": "code", "source": "print(1)", "metadata": None}], "metadata": {}},
                )
            return httpx.Response(200, json={"id": "nb_weird_meta", "name": "weird.ipynb", "size": "120"})
        return httpx.Response(404)

    drive_service = DriveService(http_client=httpx.AsyncClient(transport=httpx.MockTransport(drive_handler)))
    listed = await drive_service.list_notebooks("tok")
    assert [n.id for n in listed.notebooks] == ["nb_p1", "nb_p2"]

    weird = await drive_service.get_notebook_content("tok", "nb_weird_meta")
    assert len(weird.cells) == 1

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as huge_exc:
        await drive_service.get_notebook_content("tok", "nb_huge")
    assert huge_exc.value.status_code == 413

    # 2) Scoped /runtime/idle-signal and backend watchdog_monitor check_idle_sessions_once
    s1 = store.create_session(
        user=UserProfile(id="u-a", email="a@example.com", name="A"),
        access_token="tok-a",
        refresh_token="ref-a",
        expires_in=-10,
    )
    s1.runtime_session_id = "rt-a"
    s1.runtime_state = "running"
    s1.last_activity_ts = time.time() - 1550

    s2 = store.create_session(
        user=UserProfile(id="u-b", email="b@example.com", name="B"),
        access_token="tok-b",
    )
    s2.runtime_session_id = "rt-b"
    s2.runtime_state = "running"
    s2.last_activity_ts = time.time()

    mcp_ops: list[tuple[str, str]] = []

    def mcp_and_auth_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://colaboratory.googleapis.com/mcp":
            body = json.loads(request.content.decode("utf-8"))
            mcp_ops.append((body["params"]["name"], request.headers.get("Authorization", "")))
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        return httpx.Response(404)

    bridge = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(mcp_and_auth_handler)),
    )
    app = create_app(settings=settings)
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_ws_manager] = lambda: ws_manager
    app.dependency_overrides[get_colab_bridge] = lambda: bridge

    client = TestClient(app)
    # Ambiguous idle-signal without session_id/runtime_session_id rejected with 409
    ambig = client.post(
        "/runtime/idle-signal",
        json={"event": "idle_warning_25m", "idle_seconds": 1500, "remaining_seconds": 300},
        headers={"X-Watchdog-Secret": "wd-secret-scope"},
    )
    assert ambig.status_code == 409

    # Scoped idle-signal only updates s1, leaves s2 untouched
    scoped = client.post(
        "/runtime/idle-signal",
        json={
            "event": "idle_warning_25m",
            "idle_seconds": 1500,
            "remaining_seconds": 300,
            "session_id": s1.session_id,
        },
        headers={"X-Watchdog-Secret": "wd-secret-scope"},
    )
    assert scoped.status_code == 200
    assert s1.runtime_state == "warning_25m"
    assert s2.runtime_state == "running"

    # Backend watchdog monitor: at 30m idle on s1, cancels approvals, stops runtime, sets auto_closed
    fut = ws_manager.create_approval_future(s1.session_id, "apr-wd")
    s1.last_activity_ts = time.time() - 1850
    await check_idle_sessions_once(app)
    assert s1.runtime_state == "auto_closed"
    assert s1.runtime_session_id is None
    assert s1.gpu is None
    assert fut.cancelled() is True
    assert s2.runtime_state == "running"
    assert ("delete_runtime", "Bearer tok-a") in mcp_ops


@pytest.mark.asyncio
async def test_drive_streaming_413_failed_token_dedup_and_runtime_lifecycle_fixes() -> None:
    import asyncio
    import time

    from fastapi import HTTPException
    from app.main import check_idle_sessions_once
    from app.services.drive_service import MAX_NOTEBOOK_BYTES, ensure_valid_access_token

    # 1) Drive streaming ?alt=media aborts with 413 when streamed bytes exceed MAX_NOTEBOOK_BYTES (even without size in metadata)
    def huge_stream_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/drive/v3/files/nb_stream_big":
            if request.url.params.get("alt") == "media":
                return httpx.Response(200, content=b"x" * (MAX_NOTEBOOK_BYTES + 1024))
            return httpx.Response(200, json={"id": "nb_stream_big", "name": "big.ipynb"})
        return httpx.Response(404)

    drive_svc = DriveService(http_client=httpx.AsyncClient(transport=httpx.MockTransport(huge_stream_handler)))
    with pytest.raises(HTTPException) as exc_413:
        await drive_svc.get_notebook_content("tok", "nb_stream_big")
    assert exc_413.value.status_code == 413

    # 2) Concurrent 401 waiters passing failed_token do NOT double-refresh
    settings = Settings(
        auth_proxy_url="https://auth.colab-agent.workers.dev",
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
        watchdog_shared_secret="wd-secret-lifecycle",
        llama_server_base_url="http://127.0.0.1:19997",
    )
    store = SessionStore(secret_key=settings.session_secret_key)
    sess = store.create_session(
        user=UserProfile(id="u-dedup", email="d@example.com", name="Dedup"),
        access_token="tok-stale",
        refresh_token="ref-1",
        expires_in=3600,
    )
    refresh_calls = {"n": 0}

    def refresh_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://auth.colab-agent.workers.dev/auth/refresh":
            refresh_calls["n"] += 1
            return httpx.Response(200, json={"access_token": f"tok-fresh-{refresh_calls['n']}", "expires_in": 3600})
        return httpx.Response(404)

    refresh_client = httpx.AsyncClient(transport=httpx.MockTransport(refresh_handler))
    t1, t2 = await asyncio.gather(
        ensure_valid_access_token(sess, settings, store, refresh_client, failed_token="tok-stale"),
        ensure_valid_access_token(sess, settings, store, refresh_client, failed_token="tok-stale"),
    )
    assert refresh_calls["n"] == 1
    assert t1 == "tok-fresh-1" and t2 == "tok-fresh-1"

    # 3) GET /runtime/status remote llama health fallback + start_runtime stops prior runtime + idle-signal clears gpu
    stopped_runtimes: list[str] = []

    def mcp_and_health_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "http://127.0.0.1:19997/health":
            raise httpx.ConnectError("No local tunnel")
        if str(request.url) == "https://colaboratory.googleapis.com/mcp":
            body = json.loads(request.content.decode("utf-8"))
            tool = body["params"]["name"]
            args = body["params"]["arguments"]
            if tool == "delete_runtime":
                stopped_runtimes.append(args["name"])
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
            if tool == "list_runtimes":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"runtimes": []}})
            if tool == "list_runtime_specs":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {"runtimeSpecs": [{"eligible": True, "key": {"variant": "VARIANT_GPU", "accelerator": "T4", "shape": "SHAPE_STANDARD"}}]},
                    },
                )
            if tool == "create_runtime":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"name": "runtimes/new-rt"}})
            if tool == "create_session":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"name": "runtimes/new-rt/sessions/s2"}})
            if tool == "execute_code":
                code = args.get("code", "")
                if "nvidia-smi" in code:
                    return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": "Tesla T4, 15360, 14900\n"}})
                if "/health" in code:
                    return httpx.Response(
                        200,
                        json={
                            "jsonrpc": "2.0",
                            "id": body["id"],
                            "result": {"stdout": "{noisy line}\n" + json.dumps({"status": 200, "body": '{"status":"ok"}'})},
                        },
                    )
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": "ok"}})
        return httpx.Response(404)

    bridge = ColabBridge(settings=settings, http_client=httpx.AsyncClient(transport=httpx.MockTransport(mcp_and_health_handler)))
    ws_manager = WebSocketManager()
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_colab_bridge] = lambda: bridge
    app.dependency_overrides[get_ws_manager] = lambda: ws_manager
    client = TestClient(app)
    client.cookies.set("colab_agent_sid", sess.session_id)

    sess.runtime_session_id = "runtimes/old-rt/sessions/s1"
    sess.runtime_state = "running"
    sess.active_model_id = "qwen2.5-coder-7b-q4_k_m"
    sess.gpu = parse_nvidia_smi_output("Tesla T4, 15360, 14900")

    # GET /runtime/status falls back to remote llama health (and handles noisy non-JSON line)
    status_resp = client.get("/runtime/status")
    assert status_resp.status_code == 200
    assert status_resp.json()["llama_server_healthy"] is True

    # start_runtime stops prior runtime before replacing it
    start_resp = client.post("/runtime/start", json={})
    assert start_resp.status_code == 200
    assert "runtimes/old-rt" in stopped_runtimes
    assert sess.runtime_session_id == "runtimes/new-rt/sessions/s2"

    # idle-signal runtime_auto_closed clears session.gpu = None
    close_resp = client.post(
        "/runtime/idle-signal",
        json={"event": "runtime_auto_closed", "idle_seconds": 1800, "remaining_seconds": 0, "session_id": sess.session_id},
        headers={"X-Watchdog-Secret": "wd-secret-lifecycle"},
    )
    assert close_resp.status_code == 200
    assert sess.gpu is None

    # 4) Non-loopback host validation in check_remote_llama_health & relay_remote_llama_chat_completion
    with pytest.raises(ValueError):
        await bridge.check_remote_llama_health(access_token="tok", runtime_session_id="rt", host="169.254.169.254")
    with pytest.raises(ValueError):
        await bridge.relay_remote_llama_chat_completion(access_token="tok", runtime_session_id="rt", payload={}, host="evil.com")

    # 5) Expired runtime session pruned from SessionStore stops its Colab runtime in check_idle_sessions_once
    exp_store = SessionStore(ttl_seconds=1, secret_key=settings.session_secret_key)
    exp_sess = exp_store.create_session(
        user=UserProfile(id="u-exp-rt", email="ert@example.com", name="ExpRT"),
        access_token="tok-exp-rt",
    )
    exp_sess.runtime_session_id = "runtimes/pruned-rt/sessions/s9"
    exp_sess.runtime_state = "running"
    exp_sess.updated_at = time.time() - 10
    app.dependency_overrides[get_session_store] = lambda: exp_store
    stopped_runtimes.clear()
    await check_idle_sessions_once(app)
    assert "runtimes/pruned-rt" in stopped_runtimes

    # 6) bootstrap_runtime_scripts passes _allow_cli_fallback=False when watchdog_secret is set
    import app.services.colab_bridge as cb_mod
    seen_fallback_flags: list[bool] = []
    orig_exec = bridge.execute_code

    async def spy_exec(**kwargs: object):
        seen_fallback_flags.append(bool(kwargs.get("_allow_cli_fallback", True)))
        return await orig_exec(**kwargs)

    bridge.execute_code = spy_exec  # type: ignore[method-assign]
    await bridge.bootstrap_runtime_scripts(
        access_token="tok",
        runtime_session_id="rt-1",
        backend_callback_url="https://backend.example.com",
        watchdog_secret="real-secret",
    )
    assert seen_fallback_flags == [False]
    _ = cb_mod


def test_start_and_stop_runtime_do_not_wedge_state_on_oauth_refresh_failure(monkeypatch) -> None:
    import time
    from fastapi import HTTPException
    import app.routers.runtime as runtime_router

    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
    )
    store = SessionStore(secret_key=settings.session_secret_key)
    ws_manager = WebSocketManager()
    session = store.create_session(
        user=UserProfile(id="u-oauth-fail", email="of@example.com", name="OAuth Fail"),
        access_token="ya29.expired",
        refresh_token="1//revoked-refresh-token",
        expires_in=-60,
    )
    session.runtime_state = "disconnected"

    def mcp_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://colaboratory.googleapis.com/mcp":
            return httpx.Response(401, text="Token expired")
        return httpx.Response(404)

    bridge = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(mcp_handler)),
    )
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_colab_bridge] = lambda: bridge
    app.dependency_overrides[get_ws_manager] = lambda: ws_manager
    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    async def raise_401(**kwargs):
        raise HTTPException(status_code=401, detail="Revoked refresh token")

    monkeypatch.setattr(runtime_router, "ensure_valid_access_token", raise_401)

    # 1) start_runtime when OAuth refresh fails (401) -> state NOT stuck in 'starting'
    start_fail = client.post("/runtime/start", json={"notebook_id": "nb_12345"})
    assert start_fail.status_code == 401
    assert session.runtime_state == "disconnected"
    assert session.notebook_id is None

    # 2) stop_runtime when OAuth refresh fails (401) AND remote stop fails -> STILL disconnects cleanly
    session.runtime_session_id = "runtimes/rt-wedged/sessions/s1"
    session.runtime_state = "running"
    session.gpu = parse_nvidia_smi_output("Tesla T4, 15360, 14900")
    session.active_model_id = "qwen2.5-coder-7b-q4_k_m"
    session.token_expires_at = time.time() - 100

    stop_ok = client.post("/runtime/stop")
    assert stop_ok.status_code == 200
    assert stop_ok.json()["state"] == "disconnected"
    assert session.runtime_state == "disconnected"
    assert session.runtime_session_id is None
    assert session.gpu is None
    assert session.active_model_id is None

    # 3) stop_runtime & start_runtime when Auth Proxy is unreachable (502)
    async def raise_502(**kwargs):
        raise HTTPException(status_code=502, detail="Auth Proxy unreachable")

    monkeypatch.setattr(runtime_router, "ensure_valid_access_token", raise_502)
    start_502 = client.post("/runtime/start", json={})
    assert start_502.status_code == 502
    assert session.runtime_state == "disconnected"

    session.runtime_session_id = "runtimes/rt-502/sessions/s1"
    session.runtime_state = "running"
    stop_502 = client.post("/runtime/stop")
    assert stop_502.status_code == 200
    assert session.runtime_state == "disconnected"
    assert session.runtime_session_id is None


def test_runtime_subscription_endpoint_and_parser() -> None:
    # 1) Direct parser tests (never fabricates balance or tier)
    free = parse_subscription_response({"subscriptionTier": "SUBSCRIPTION_TIER_FREE"})
    assert free.tier == "FREE"
    assert free.label == "Free"
    assert free.raw_tier == "SUBSCRIPTION_TIER_FREE"
    assert free.paid_compute_units_balance is None

    pro = parse_subscription_response(
        {"subscriptionTier": "SUBSCRIPTION_TIER_PRO", "paidComputeUnitsBalance": 0}
    )
    assert pro.tier == "PRO"
    assert pro.label == "Pro"
    assert pro.paid_compute_units_balance == 0.0

    pro_plus = parse_subscription_response(
        {"subscription_tier": "SUBSCRIPTION_TIER_PRO_PLUS", "paid_compute_units_balance": 482.5}
    )
    assert pro_plus.tier == "PRO_PLUS"
    assert pro_plus.label == "Pro+"
    assert pro_plus.paid_compute_units_balance == 482.5

    weird = parse_subscription_response(
        {"subscriptionTier": "SUBSCRIPTION_TIER_ENTERPRISE", "paidComputeUnitsBalance": -5.0}
    )
    assert weird.tier == "UNKNOWN"
    assert weird.label == "Bilinmiyor"
    assert weird.raw_tier == "SUBSCRIPTION_TIER_ENTERPRISE"
    assert weird.paid_compute_units_balance is None

    nan_bal = parse_subscription_response({"paidComputeUnitsBalance": float("nan")})
    assert nan_bal.tier == "UNKNOWN"
    assert nan_bal.paid_compute_units_balance is None

    # 2) GET /runtime/subscription endpoint (Free, Pro, Pro+, and graceful degradation on non-auth MCP error)
    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
    )
    store = SessionStore()
    session = store.create_session(
        user=UserProfile(id="u-sub", email="sub@example.com", name="Sub User"),
        access_token="ya29.sub-token",
    )

    current_response_mode = {"mode": "PRO_PLUS"}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) != "https://colaboratory.googleapis.com/mcp":
            return httpx.Response(404)
        body = json.loads(request.content.decode("utf-8"))
        assert body["params"]["name"] == "get_subscription"
        assert body["params"]["arguments"] == {}
        mode = current_response_mode["mode"]
        if mode == "FREE":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"subscriptionTier": "SUBSCRIPTION_TIER_FREE"}},
            )
        if mode == "PRO":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"subscriptionTier": "SUBSCRIPTION_TIER_PRO", "paidComputeUnitsBalance": 95.25},
                },
            )
        if mode == "PRO_PLUS":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"subscriptionTier": "SUBSCRIPTION_TIER_PRO_PLUS", "paidComputeUnitsBalance": 500.0},
                },
            )
        return httpx.Response(500, text="Temporary Colab subscription backend failure")

    bridge = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_colab_bridge] = lambda: bridge

    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    for mode, exp_tier, exp_label, exp_bal in (
        ("FREE", "FREE", "Free", None),
        ("PRO", "PRO", "Pro", 95.25),
        ("PRO_PLUS", "PRO_PLUS", "Pro+", 500.0),
        ("ERROR", "UNKNOWN", "Bilinmiyor", None),
    ):
        current_response_mode["mode"] = mode
        resp = client.get("/runtime/subscription")
        assert resp.status_code == 200
        data = resp.json()
        assert data["tier"] == exp_tier
        assert data["label"] == exp_label
        assert data["paid_compute_units_balance"] == exp_bal


def test_variant_cpu_runtime_start_and_strict_validation() -> None:
    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
        llama_server_base_url="http://127.0.0.1:19996",
    )
    store = SessionStore()
    ws_manager = WebSocketManager()
    session = store.create_session(
        user=UserProfile(id="u-cpu", email="cpu@example.com", name="CPU User"),
        access_token="ya29.cpu-token",
    )

    created_specs: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "http://127.0.0.1:19996/health":
            raise httpx.ConnectError("no local llama")
        if str(request.url) != "https://colaboratory.googleapis.com/mcp":
            return httpx.Response(404)
        body = json.loads(request.content.decode("utf-8"))
        tool = body["params"]["name"]
        args = body["params"].get("arguments", {})

        if tool == "list_runtimes":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"runtimes": []}})
        if tool == "create_runtime":
            spec = args["runtime"]["runtimeSpec"]
            created_specs.append(spec)
            assert spec == {"variant": "VARIANT_CPU", "shape": "SHAPE_STANDARD"}
            assert "accelerator" not in spec
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"name": "runtimes/cpu-rt-1", "runtimeSpec": spec}},
            )
        if tool == "create_session":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"name": "runtimes/cpu-rt-1/sessions/s-cpu"}},
            )
        if tool == "execute_code":
            code = args.get("code", "")
            if "nvidia-smi" in code:
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": "", "stderr": "nvidia-smi: not found", "exit_code": 127}},
                )
            if "/proc/meminfo" in code:
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": "MemTotal:       13312000 kB\n"}},
                )
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": "ok"}})
        return httpx.Response(404)

    bridge = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_colab_bridge] = lambda: bridge
    app.dependency_overrides[get_ws_manager] = lambda: ws_manager

    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    # Contradictory VARIANT_CPU + GPU accelerator rejected with 400
    bad_cpu = client.post("/runtime/start", json={"variant": "VARIANT_CPU", "accelerator": "L4"})
    assert bad_cpu.status_code == 400

    # VARIANT_CPU succeeds with gpu=None and measured system_ram_total_gb
    with client.websocket_connect("/ws/agent") as ws:
        cpu_resp = client.post(
            "/runtime/start",
            json={"variant": "VARIANT_CPU", "shape": "SHAPE_STANDARD"},
        )
        assert cpu_resp.status_code == 200
        body = cpu_resp.json()
        assert body["state"] == "running"
        assert body["gpu"] is None
        assert body["system_ram_total_gb"] == parse_meminfo_total_gb("MemTotal:       13312000 kB")
        assert "Connected to Colab CPU runtime" in body["message"]
        assert created_specs == [{"variant": "VARIANT_CPU", "shape": "SHAPE_STANDARD"}]

        ws_ev = ws.receive_json()
        assert ws_ev["type"] == "runtime_metrics"
        assert ws_ev["gpu_name"] is None
        assert ws_ev["vram_total_gb"] == 0.0

        hb = client.post("/runtime/heartbeat", json={"source": "user"})
        assert hb.status_code == 200


def test_external_runtimes_detection_and_confirmation_guard() -> None:
    import pytest as _pytest

    assert validate_runtime_name("runtimes/rt_abc-123.xyz") == "runtimes/rt_abc-123.xyz"
    for bad_name in ("../evil", "runtimes/bad/extra", "runtimes/..", "rt-missing-prefix", "runtimes/bad$char"):
        with _pytest.raises(ValueError):
            validate_runtime_name(bad_name)

    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
        llama_server_base_url="http://127.0.0.1:19995",
    )
    store = SessionStore()
    ws_manager = WebSocketManager()
    session = store.create_session(
        user=UserProfile(id="u-ext", email="ext@example.com", name="Ext User"),
        access_token="ya29.ext-token",
    )
    session.runtime_session_id = "runtimes/app-managed-t4/sessions/s0"
    session.runtime_state = "running"

    deleted_runtimes: list[str] = []
    created_specs: list[dict[str, object]] = []
    active_runtimes_state = [
        {
            "name": "runtimes/app-managed-t4",
            "runtimeSpec": {"variant": "VARIANT_GPU", "accelerator": "T4", "shape": "SHAPE_STANDARD"},
        },
        {
            "name": "runtimes/browser-ext-l4",
            "runtimeSpec": {"variant": "VARIANT_GPU", "accelerator": "L4", "shape": "SHAPE_STANDARD"},
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "http://127.0.0.1:19995/health":
            raise httpx.ConnectError("no local llama")
        if str(request.url) != "https://colaboratory.googleapis.com/mcp":
            return httpx.Response(404)
        body = json.loads(request.content.decode("utf-8"))
        tool = body["params"]["name"]
        args = body["params"].get("arguments", {})

        if tool == "list_runtimes":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"runtimes": list(active_runtimes_state)}},
            )
        if tool == "delete_runtime":
            rt_name = str(args["name"])
            deleted_runtimes.append(rt_name)
            active_runtimes_state[:] = [r for r in active_runtimes_state if r["name"] != rt_name]
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if tool == "create_runtime":
            spec = args["runtime"]["runtimeSpec"]
            created_specs.append(spec)
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"name": "runtimes/new-l4", "runtimeSpec": spec}},
            )
        if tool == "create_session":
            assert args["parent"] == "runtimes/new-l4"
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"name": "runtimes/new-l4/sessions/s-new"}},
            )
        if tool == "execute_code":
            code = args.get("code", "")
            if "nvidia-smi" in code:
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": "NVIDIA L4, 23034, 22450\n"}},
                )
            if "/proc/meminfo" in code:
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": "MemTotal:       55574528 kB\n"}},
                )
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": "ok"}})
        return httpx.Response(404)

    bridge = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_colab_bridge] = lambda: bridge
    app.dependency_overrides[get_ws_manager] = lambda: ws_manager

    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    # 1) GET /runtime/external distinguishes managed vs external runtimes
    ext_resp = client.get("/runtime/external")
    assert ext_resp.status_code == 200
    ext_body = ext_resp.json()
    assert ext_body["external_count"] == 1
    by_name = {item["name"]: item for item in ext_body["runtimes"]}
    assert by_name["runtimes/app-managed-t4"]["managed_by_app"] is True
    assert by_name["runtimes/app-managed-t4"]["label"] == "NVIDIA T4 · Standard"
    assert by_name["runtimes/browser-ext-l4"]["managed_by_app"] is False
    assert by_name["runtimes/browser-ext-l4"]["label"] == "NVIDIA L4 · Standard"

    # 2) POST /runtime/start with terminate_external_runtimes=False -> 409 EXTERNAL_RUNTIMES_ACTIVE, NO delete_runtime
    blocked = client.post("/runtime/start", json={"accelerator": "L4", "shape": "SHAPE_STANDARD"})
    assert blocked.status_code == 409
    detail = blocked.json()["detail"]
    assert detail["code"] == "EXTERNAL_RUNTIMES_ACTIVE"
    assert len(detail["external_runtimes"]) == 1
    assert detail["external_runtimes"][0]["name"] == "runtimes/browser-ext-l4"
    assert deleted_runtimes == []
    assert session.runtime_state == "running"
    assert session.runtime_session_id == "runtimes/app-managed-t4/sessions/s0"

    # 3) POST /runtime/start with terminate_external_runtimes=True -> stops prior + deletes external + starts new L4
    confirmed = client.post(
        "/runtime/start",
        json={"accelerator": "L4", "shape": "SHAPE_STANDARD", "terminate_external_runtimes": True},
    )
    assert confirmed.status_code == 200
    assert "runtimes/app-managed-t4" in deleted_runtimes
    assert "runtimes/browser-ext-l4" in deleted_runtimes
    assert confirmed.json()["gpu"]["name"] == "NVIDIA L4"
    assert session.runtime_session_id == "runtimes/new-l4/sessions/s-new"
    assert created_specs == [{"variant": "VARIANT_GPU", "accelerator": "L4", "shape": "SHAPE_STANDARD"}]


def test_start_runtime_failure_after_cleanup_reconciles_status_and_external_runtimes() -> None:
    from app.schemas.runtime import GpuInfo

    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
        llama_server_base_url="http://127.0.0.1:19996",
    )
    store = SessionStore()
    ws_manager = WebSocketManager()
    session = store.create_session(
        user=UserProfile(id="u-rec", email="rec@example.com", name="Reconcile User"),
        access_token="ya29.rec-token",
    )
    session.runtime_session_id = "runtimes/app-managed-t4/sessions/s0"
    session.runtime_state = "warning_25m"
    session.warning_active = True
    session.active_model_id = "qwen2.5-coder-7b-instruct-q4_k_m"
    session.llama_server_healthy = True
    session.gpu = GpuInfo(
        name="Tesla T4",
        vram_total_mb=15360,
        vram_free_mb=14336,
        vram_total_gb=15.0,
        vram_free_gb=14.0,
        vram_used_gb=1.0,
        vram_tier="16GB_CLASS",
    )

    deleted_runtimes: list[str] = []
    active_runtimes_state = [
        {
            "name": "runtimes/app-managed-t4",
            "runtimeSpec": {"variant": "VARIANT_GPU", "accelerator": "T4", "shape": "SHAPE_STANDARD"},
        },
        {
            "name": "runtimes/browser-ext-l4",
            "runtimeSpec": {"variant": "VARIANT_GPU", "accelerator": "L4", "shape": "SHAPE_STANDARD"},
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "http://127.0.0.1:19996/health":
            raise httpx.ConnectError("no local llama")
        if str(request.url) != "https://colaboratory.googleapis.com/mcp":
            return httpx.Response(404)
        body = json.loads(request.content.decode("utf-8"))
        tool = body["params"]["name"]
        args = body["params"].get("arguments", {})

        if tool == "list_runtimes":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"runtimes": list(active_runtimes_state)}},
            )
        if tool == "delete_runtime":
            rt_name = str(args["name"])
            deleted_runtimes.append(rt_name)
            active_runtimes_state[:] = [r for r in active_runtimes_state if r["name"] != rt_name]
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if tool == "create_runtime":
            spec = args["runtime"]["runtimeSpec"]
            if spec.get("accelerator") == "L4":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "error": {"code": -32000, "message": "FAILED_PRECONDITION: L4 quota unavailable"},
                    },
                )
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"name": "runtimes/new-t4", "runtimeSpec": spec}},
            )
        if tool == "create_session":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"name": "runtimes/new-t4/sessions/s1"}},
            )
        if tool == "execute_code":
            code = args.get("code", "")
            if "nvidia-smi" in code:
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": "Tesla T4, 15360, 14848\n"}},
                )
            if "/proc/meminfo" in code:
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": "MemTotal:       13290460 kB\n"}},
                )
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": "ok"}})
        return httpx.Response(404)

    bridge = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_colab_bridge] = lambda: bridge
    app.dependency_overrides[get_ws_manager] = lambda: ws_manager

    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    # Confirmed start on L4 stops prior managed runtime + deletes external runtime, then fails with 409
    failed = client.post(
        "/runtime/start",
        json={"accelerator": "L4", "shape": "SHAPE_STANDARD", "terminate_external_runtimes": True},
    )
    assert failed.status_code == 409
    assert "runtimes/app-managed-t4" in deleted_runtimes
    assert "runtimes/browser-ext-l4" in deleted_runtimes

    # Immediate status & external reconciliation endpoints reflect the clean post-cleanup state
    status_resp = client.get("/runtime/status")
    assert status_resp.status_code == 200
    status_body = status_resp.json()
    assert status_body["state"] == "error"
    assert status_body["session_id"] is None
    assert status_body["gpu"] is None
    assert status_body["active_model_id"] is None
    assert status_body["llama_server_healthy"] is False
    assert status_body["warning_active"] is False

    ext_resp = client.get("/runtime/external")
    assert ext_resp.status_code == 200
    assert ext_resp.json() == {"runtimes": [], "external_count": 0}

    # Switching selector to T4 and starting without terminate_external_runtimes succeeds immediately
    retried = client.post(
        "/runtime/start",
        json={"accelerator": "T4", "shape": "SHAPE_STANDARD", "terminate_external_runtimes": False},
    )
    assert retried.status_code == 200
    assert retried.json()["state"] == "running"
    assert retried.json()["gpu"]["name"] == "Tesla T4"


def test_runtime_status_caches_remote_llama_health_for_120s() -> None:
    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
        llama_server_base_url="http://127.0.0.1:19995",
    )
    store = SessionStore(secret_key=settings.session_secret_key)
    session = store.create_session(
        user=UserProfile(id="u-cache", email="cache@example.com", name="Cache"),
        access_token="ya29.cache-token",
    )
    session.runtime_session_id = "runtimes/rt-cache/sessions/s1"
    session.runtime_state = "running"
    session.active_model_id = "qwen2.5-coder-7b-q4_k_m"
    session.llama_server_healthy = False
    session.last_remote_llama_health_ts = 0.0

    remote_health_calls = 0

    class CountingBridge(ColabBridge):
        async def check_llama_server_health(self, base_url: str) -> bool:
            return False

        async def check_remote_llama_health(
            self,
            *,
            access_token: str,
            runtime_session_id: str,
            runtime_endpoint: str | None = None,
            host: str = "127.0.0.1",
            port: int = 8080,
        ) -> bool:
            nonlocal remote_health_calls
            remote_health_calls += 1
            return True

    bridge = CountingBridge(settings=settings)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_colab_bridge] = lambda: bridge

    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    first = client.get("/runtime/status")
    assert first.status_code == 200
    assert first.json()["llama_server_healthy"] is True
    assert remote_health_calls == 1
    assert session.last_remote_llama_health_ts > 0.0

    # Immediate second poll uses 120s cache without calling check_remote_llama_health again
    second = client.get("/runtime/status")
    assert second.status_code == 200
    assert second.json()["llama_server_healthy"] is True
    assert remote_health_calls == 1


@pytest.mark.asyncio
async def test_colab_bridge_call_mcp_tool_retries_on_http_429() -> None:
    from app.services.colab_bridge import ColabBridgeError

    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
    )
    sleep_delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    # 1) 429 with Retry-After -> 200 succeeds on retry
    attempts = 0

    def retry_then_ok_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        body = json.loads(request.content.decode("utf-8"))
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "4"}, text="Too Many Requests")
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": body["id"], "result": {"runtimes": []}},
        )

    bridge_ok = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(retry_then_ok_handler)),
        sleep_fn=fake_sleep,
    )
    res = await bridge_ok._call_mcp_tool(
        tool_name="list_runtimes",
        arguments={},
        access_token="ya29.test",
    )
    assert res == {"runtimes": []}
    assert attempts == 2
    assert sleep_delays == [4.0]

    # 2) Persistent 429 exhausts retries and raises clear Turkish + HTTP 429 error
    sleep_delays.clear()
    always_429_attempts = 0

    def always_429_handler(request: httpx.Request) -> httpx.Response:
        nonlocal always_429_attempts
        always_429_attempts += 1
        return httpx.Response(429, text="Quota exceeded")

    bridge_429 = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(always_429_handler)),
        sleep_fn=fake_sleep,
    )
    with pytest.raises(ColabBridgeError) as exc_info:
        await bridge_429._call_mcp_tool(
            tool_name="list_runtimes",
            arguments={},
            access_token="ya29.test",
        )
    assert always_429_attempts == 3
    assert sleep_delays == [3.0, 6.0]
    err_msg = str(exc_info.value)
    assert "HTTP 429" in err_msg
    assert "Google Colab dakikalık istek sınırına" in err_msg

