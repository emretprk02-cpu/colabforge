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
    validate_accelerator,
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

    # 1) Valid watchdog secret + callback URL -> uploads all 3 real scripts and spawns watchdog via env
    res = await bridge.bootstrap_runtime_scripts(
        access_token="ya29.tok",
        runtime_session_id="rt-boot-1",
        backend_callback_url="http://localhost:8000",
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
    assert "WATCHDOG_SHARED_SECRET" in code
    assert "--watchdog-secret" not in code

    # 2) Placeholder/empty watchdog secret -> uploads scripts without spawning watchdog
    res_no_wd = await bridge.bootstrap_runtime_scripts(
        access_token="ya29.tok",
        runtime_session_id="rt-boot-1",
        backend_callback_url="http://localhost:8000",
        watchdog_secret="replace-with-watchdog-shared-secret",
    )
    assert res_no_wd.status == "ok"
    assert len(dispatched_codes) == 2
    assert "'--spawn'" not in dispatched_codes[1]
    assert "download_model.py" in dispatched_codes[1]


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

    def handler(request: httpx.Request) -> httpx.Response:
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
                # An active T4 exists, but user explicitly requests A100 + SHAPE_HIGHMEM
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "runtimes": [
                                {
                                    "name": "runtimes/active-t4",
                                    "runtimeSpec": {
                                        "variant": "VARIANT_GPU",
                                        "accelerator": "T4",
                                        "shape": "SHAPE_STANDARD",
                                    },
                                }
                            ]
                        },
                    },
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

    # Explicit A100 + High-RAM ignores mismatched active T4 and provisions A100 High-RAM
    start_resp = client.post(
        "/runtime/start",
        json={"accelerator": "A100", "shape": "SHAPE_HIGHMEM"},
    )
    assert start_resp.status_code == 200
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

    # 1) Requested L4 hits Precondition check failed -> falls back to T4 + reads /proc/meminfo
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

    fb_resp = client.post("/runtime/start", json={"accelerator": "L4", "shape": "SHAPE_STANDARD"})
    assert fb_resp.status_code == 200
    assert tried_on_fallback == ["L4", "T4"]
    fb_body = fb_resp.json()
    assert fb_body["gpu"]["name"] == "Tesla T4"
    assert fb_body["system_ram_total_gb"] == parse_meminfo_total_gb("MemTotal:       13312000 kB")
    assert "otomatik olarak NVIDIA T4" in fb_body["message"]

    stop_resp = client.post("/runtime/stop")
    assert stop_resp.status_code == 200
    assert client.get("/runtime/status").json()["system_ram_total_gb"] is None

    # 2) All eligible specs fail FAILED_PRECONDITION -> HTTP 409 Turkish guidance, NO local colab CLI noise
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
    fail_resp = client.post("/runtime/start", json={"accelerator": "L4", "shape": "SHAPE_STANDARD"})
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
    assert fut.cancelled() is True
    assert s2.runtime_state == "running"
    assert ("delete_runtime", "Bearer tok-a") in mcp_ops
