from __future__ import annotations

import json

import httpx
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.main import create_app
from app.schemas.auth import UserProfile
from app.services.colab_bridge import ColabBridge, get_colab_bridge, parse_nvidia_smi_output
from app.services.model_catalog import (
    CUDA_OVERHEAD_GB,
    MODEL_CATALOG,
    calculate_required_vram_gb,
    get_compatible_models,
)
from app.services.session_store import SessionStore, get_session_store


def test_dynamic_vram_formula_across_entire_catalog() -> None:
    resp_t4 = get_compatible_models(available_vram_gb=15.0, gpu_name="Tesla T4")
    assert len(resp_t4.models) == len(MODEL_CATALOG)

    by_id = {m.id: m for m in resp_t4.models}
    for entry in resp_t4.models:
        expected = calculate_required_vram_gb(
            entry.model_weight_gb,
            entry.kv_cache_q8_0_gb,
            CUDA_OVERHEAD_GB,
        )
        assert entry.required_vram_gb == expected
        assert entry.compatible is (expected <= 15.0)
        if not entry.compatible:
            assert entry.locked_reason is not None

    assert by_id["qwen2.5-coder-7b-q4_k_m"].compatible is True
    assert by_id["qwen2.5-coder-14b-q4_k_m"].compatible is True
    assert by_id["qwen2.5-coder-32b-q4_k_m"].compatible is False
    assert by_id["llama-3.3-70b-instruct-q4_k_m"].compatible is False

    resp_a100_80 = get_compatible_models(available_vram_gb=80.0, gpu_name="NVIDIA A100-SXM4-80GB")
    assert all(m.compatible for m in resp_a100_80.models)


def test_deploy_blocks_locked_model_with_422_and_deploys_compatible_model() -> None:
    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
        llama_server_base_url="http://127.0.0.1:8080",
    )
    store = SessionStore()
    session = store.create_session(
        user=UserProfile(id="u3", email="u3@example.com", name="User Three"),
        access_token="ya29.model-token",
    )
    session.runtime_session_id = "colab-rt-t4"
    session.runtime_state = "running"
    session.gpu = parse_nvidia_smi_output("Tesla T4, 15360, 14900")

    executed_commands: list[str] = []

    def transport_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://colaboratory.googleapis.com/mcp":
            body = json.loads(request.content.decode("utf-8"))
            code = body["params"]["arguments"].get("code", "")
            executed_commands.append(code)
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"stdout": '{"ok": true}', "stderr": "", "exit_code": 0},
                },
            )
        if str(request.url) == "http://127.0.0.1:8080/health":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404)

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(transport_handler))
    bridge = ColabBridge(settings=settings, http_client=async_client)

    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_colab_bridge] = lambda: bridge

    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    compat_resp = client.get("/models/compatible")
    assert compat_resp.status_code == 200
    assert compat_resp.json()["available_vram_gb"] == 15.0

    # Deploying a 70B model on a 15GB T4 MUST be rejected with HTTP 422
    locked_resp = client.post(
        "/models/deploy",
        json={"model_id": "llama-3.3-70b-instruct-q4_k_m"},
    )
    assert locked_resp.status_code == 422
    assert executed_commands == []

    # Deploying unknown model returns 404
    missing_resp = client.post("/models/deploy", json={"model_id": "non-existent-model"})
    assert missing_resp.status_code == 404

    # Deploying a compatible 7B model invokes download_model.py + start_llama_server.py + /health
    ok_resp = client.post(
        "/models/deploy",
        json={"model_id": "deepseek-r1-distill-qwen-7b-q4_k_m", "context_length": 8192},
    )
    assert ok_resp.status_code == 200
    payload = ok_resp.json()
    assert payload["ok"] is True
    assert payload["healthy"] is True
    assert payload["context_length"] == 8192
    assert payload["model_path"] == "/content/models/DeepSeek-R1-Distill-Qwen-7B-Q4_K_M.gguf"
    assert len(executed_commands) == 2
    assert "download_model.py" in executed_commands[0]
    assert "--dest-dir /content/models" in executed_commands[0]
    assert "start_llama_server.py" in executed_commands[1]


def test_verified_coding_systems_cybersec_models_vram_tiers_and_tags() -> None:
    expected_new_ids = {
        "qwen2.5-coder-7b-abliterated-q4",
        "whiterabbitneo-2.5-coder-7b-q4",
        "dolphin3.0-llama3.1-8b-q4",
        "qwen2.5-coder-14b-abliterated-q4",
        "deepseek-r1-14b-abliterated-q4",
        "dolphin-mistral-24b-venice-q4",
        "qwen2.5-coder-32b-abliterated-q4",
    }

    t4 = {m.id: m for m in get_compatible_models(15.0, "Tesla T4").models}
    l4 = {m.id: m for m in get_compatible_models(22.49, "NVIDIA L4").models}
    a100 = {m.id: m for m in get_compatible_models(40.0, "NVIDIA A100-SXM4-40GB").models}

    assert expected_new_ids.issubset(t4.keys())

    # T4 (15.0 GB): 7B/8B/14B models fit; 24B Venice (17.65 GB) and 32B abliterated (22.39 GB) locked
    assert t4["qwen2.5-coder-7b-abliterated-q4"].compatible is True
    assert t4["whiterabbitneo-2.5-coder-7b-q4"].compatible is True
    assert "cybersec" in t4["whiterabbitneo-2.5-coder-7b-q4"].tags
    assert t4["dolphin3.0-llama3.1-8b-q4"].compatible is True
    assert t4["qwen2.5-coder-14b-abliterated-q4"].compatible is True
    assert t4["deepseek-r1-14b-abliterated-q4"].compatible is True
    assert t4["deepseek-r1-14b-abliterated-q4"].supports_thinking is True
    assert t4["dolphin-mistral-24b-venice-q4"].compatible is False
    assert t4["qwen2.5-coder-32b-abliterated-q4"].compatible is False

    # L4 (22.49 GB): 24B Venice (17.65 GB) and 32B abliterated (22.39 GB) both fit!
    assert l4["dolphin-mistral-24b-venice-q4"].required_vram_gb == 17.65
    assert l4["dolphin-mistral-24b-venice-q4"].compatible is True
    assert l4["qwen2.5-coder-32b-abliterated-q4"].required_vram_gb == 22.39
    assert l4["qwen2.5-coder-32b-abliterated-q4"].compatible is True

    # A100 (40.0 GB): all 7 new verified models compatible; 70B remains locked
    for mid in expected_new_ids:
        assert a100[mid].compatible is True
        assert "uncensored" in a100[mid].tags
    assert a100["llama-3.3-70b-instruct-q4_k_m"].compatible is False


def test_deploy_storage_target_nvme_and_gdrive_cache_flows() -> None:
    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
        llama_server_base_url="http://127.0.0.1:8080",
    )
    store = SessionStore()
    session = store.create_session(
        user=UserProfile(id="u-drv", email="drv@example.com", name="Drive Cache User"),
        access_token="ya29.drive-secret-token",
    )
    session.runtime_session_id = "colab-rt-l4"
    session.runtime_state = "running"
    session.gpu = parse_nvidia_smi_output("NVIDIA L4, 23034, 22450")

    scenario = {"mode": "hit"}
    executed_codes: list[str] = []

    def transport_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://colaboratory.googleapis.com/mcp":
            body = json.loads(request.content.decode("utf-8"))
            code = body["params"]["arguments"].get("code", "")
            executed_codes.append(code)

            if "drive_cache.py" in code and "'restore'" in code:
                if scenario["mode"] == "hit":
                    return httpx.Response(
                        200,
                        json={
                            "jsonrpc": "2.0",
                            "id": body["id"],
                            "result": {
                                "stdout": json.dumps(
                                    {
                                        "found": True,
                                        "file_id": "drv-cached-123",
                                        "path": "/content/models/DeepSeek-R1-Distill-Qwen-7B-Q4_K_M.gguf",
                                        "size_bytes": 4680000000,
                                    }
                                ),
                                "stderr": "",
                            },
                        },
                    )
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": json.dumps({"found": False}), "stderr": ""}},
                )

            if "drive_cache.py" in code and "'store'" in code:
                if scenario["mode"] == "quota_fail":
                    return httpx.Response(
                        200,
                        json={
                            "jsonrpc": "2.0",
                            "id": body["id"],
                            "result": {
                                "stdout": json.dumps({"error": "drive_quota_exceeded", "message": "Google Drive kotası dolu"}),
                                "stderr": "",
                                "exit_code": 3,
                            },
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "stdout": json.dumps({"stored": True, "skipped": False, "file_id": "drv-stored-456", "size_bytes": 4680000000}),
                            "stderr": "",
                        },
                    },
                )

            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": '{"ok": true}', "stderr": ""}})
        if str(request.url) == "http://127.0.0.1:8080/health":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404)

    bridge = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(transport_handler)),
    )
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_colab_bridge] = lambda: bridge
    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    # 1) Cache HIT -> skips download_model.py completely, starts llama-server from NVMe
    scenario["mode"] = "hit"
    executed_codes.clear()
    hit_resp = client.post(
        "/models/deploy",
        json={"model_id": "deepseek-r1-distill-qwen-7b-q4_k_m", "storage_target": "nvme_and_gdrive"},
    )
    assert hit_resp.status_code == 200
    hit_data = hit_resp.json()
    assert hit_data["storage_target"] == "nvme_and_gdrive"
    assert hit_data["loaded_from_drive_cache"] is True
    assert hit_data["drive_cached"] is True
    assert hit_data["drive_file_id"] == "drv-cached-123"
    assert len(executed_codes) == 2
    assert "drive_cache.py" in executed_codes[0]
    assert "download_model.py" not in executed_codes[0] and "download_model.py" not in executed_codes[1]
    assert "start_llama_server.py" in executed_codes[1]
    # Verify token is never passed in plaintext or inside subprocess _cmd argv list
    assert "ya29.drive-secret-token" not in executed_codes[0]
    assert "0o600" in executed_codes[0]
    assert "os.unlink" in executed_codes[0]
    assert "_cmd = [sys.executable, '/content/runtime_scripts/drive_cache.py'" in executed_codes[0]

    # 2) Cache MISS -> downloads from HF then stores to Drive
    scenario["mode"] = "miss"
    executed_codes.clear()
    miss_resp = client.post(
        "/models/deploy",
        json={"model_id": "deepseek-r1-distill-qwen-7b-q4_k_m", "storage_target": "nvme_and_gdrive"},
    )
    assert miss_resp.status_code == 200
    miss_data = miss_resp.json()
    assert miss_data["loaded_from_drive_cache"] is False
    assert miss_data["drive_cached"] is True
    assert miss_data["drive_file_id"] == "drv-stored-456"
    assert len(executed_codes) == 4
    assert "drive_cache.py" in executed_codes[0]
    assert "download_model.py" in executed_codes[1]
    assert "drive_cache.py" in executed_codes[2]
    assert "start_llama_server.py" in executed_codes[3]

    # 3) Store fails with Drive quota error (exit 3) -> deploy STILL succeeds on NVMe with warning
    scenario["mode"] = "quota_fail"
    executed_codes.clear()
    quota_resp = client.post(
        "/models/deploy",
        json={"model_id": "deepseek-r1-distill-qwen-7b-q4_k_m", "storage_target": "nvme_and_gdrive"},
    )
    assert quota_resp.status_code == 200
    quota_data = quota_resp.json()
    assert quota_data["ok"] is True
    assert quota_data["healthy"] is True
    assert quota_data["loaded_from_drive_cache"] is False
    assert quota_data["drive_cached"] is False
    assert "Uyarı" in quota_data["message"] and "kotası dolu" in quota_data["message"]

    # 4) NVMe-only skips drive_cache.py completely
    executed_codes.clear()
    nvme_resp = client.post(
        "/models/deploy",
        json={"model_id": "deepseek-r1-distill-qwen-7b-q4_k_m", "storage_target": "nvme"},
    )
    assert nvme_resp.status_code == 200
    assert nvme_resp.json()["storage_target"] == "nvme"
    assert nvme_resp.json()["drive_cached"] is False
    assert all("drive_cache.py" not in c for c in executed_codes)


def test_models_vram_bounds_ctx_scaling_hf_token_dynamic_ctx_and_health_cleanup() -> None:
    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
        llama_server_base_url="http://127.0.0.1:19998",
        hf_token="hf_secret_token_test",
    )
    store = SessionStore()
    session = store.create_session(
        user=UserProfile(id="u-m2", email="m2@example.com", name="M2"),
        access_token="ya29.m2",
    )
    session.runtime_session_id = "colab-rt-t4-2"
    session.runtime_state = "running"
    session.gpu = parse_nvidia_smi_output("Tesla T4, 15360, 14900")

    state: dict[str, object] = {"health_ok": True, "executed": []}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://colaboratory.googleapis.com/mcp":
            body = json.loads(request.content.decode("utf-8"))
            code = body["params"]["arguments"].get("code", "")
            executed = state["executed"]
            assert isinstance(executed, list)
            executed.append(code)
            if "start_llama_server.py" in code and "--stop" not in code:
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {"stdout": json.dumps({"ok": True, "dynamic_ctx": 6144}), "stderr": ""},
                    },
                )
            if "/health" in code:
                status_code = 200 if state["health_ok"] else 503
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {"stdout": json.dumps({"status": status_code}), "stderr": ""},
                    },
                )
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": '{"ok": true}', "stderr": ""}},
            )
        if str(request.url) == "http://127.0.0.1:19998/health":
            raise httpx.ConnectError("No local tunnel")
        return httpx.Response(404)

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

    # 1) Huge vram_gb query rejected (le=1024.0)
    assert client.get("/models/compatible?vram_gb=99999").status_code == 422

    # 2) Excessively large context_length exceeding VRAM rejected with 422
    too_big_ctx = client.post(
        "/models/deploy",
        json={"model_id": "qwen2.5-coder-7b-q4_k_m", "context_length": 262144},
    )
    assert too_big_ctx.status_code == 422

    # 3) HF_TOKEN forwarded via run_script_with_env (no plaintext secret), dynamic_ctx=6144 parsed,
    #    and remote Colab health fallback succeeds when local tunnel gives ConnectError
    ok_resp = client.post(
        "/models/deploy",
        json={"model_id": "qwen2.5-coder-7b-q4_k_m", "context_length": 8192},
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["context_length"] == 6144
    executed_list = state["executed"]
    assert isinstance(executed_list, list)
    assert "download_model.py" in executed_list[0]
    assert "hf_secret_token_test" not in executed_list[0]
    assert "0o600" in executed_list[0]

    # 4) Failed post-start health check stops llama-server and returns 503
    state["health_ok"] = False
    executed_list.clear()
    fail_resp = client.post(
        "/models/deploy",
        json={"model_id": "qwen2.5-coder-7b-q4_k_m", "context_length": 8192},
    )
    assert fail_resp.status_code == 503
    assert any("--stop" in cmd for cmd in executed_list)


def test_deploy_explicit_context_length_gates_on_scaled_vram_and_aligned_timeouts() -> None:
    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
        llama_server_base_url="http://127.0.0.1:8080",
    )
    store = SessionStore()
    session = store.create_session(
        user=UserProfile(id="u-ctx", email="ctx@example.com", name="Ctx User"),
        access_token="ya29.ctx",
    )
    session.runtime_session_id = "colab-rt-l4"
    session.runtime_state = "running"
    # L4 has 22.49 GB VRAM. qwen2.5-coder-32b-q4_k_m needs 19.85 + 3.60 + 1.5 = 24.95 GB at 16384 ctx,
    # but with explicit context_length=4096 it needs 19.85 + 0.90 + 1.5 = 22.25 GB <= 22.49 GB!
    session.gpu = parse_nvidia_smi_output("NVIDIA L4, 23034, 22450")

    executed: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://colaboratory.googleapis.com/mcp":
            body = json.loads(request.content.decode("utf-8"))
            executed.append(body["params"]["arguments"].get("code", ""))
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": '{"ok": true}', "stderr": ""}})
        if str(request.url) == "http://127.0.0.1:8080/health":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404)

    bridge = ColabBridge(settings=settings, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_colab_bridge] = lambda: bridge
    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    # Without explicit context_length -> 24.95 > 22.49 -> 422
    default_ctx_resp = client.post(
        "/models/deploy",
        json={"model_id": "qwen2.5-coder-32b-q4_k_m"},
    )
    assert default_ctx_resp.status_code == 422

    # With explicit context_length=4096 -> 22.25 <= 22.49 -> 200 and passes --health-timeout 180
    explicit_ctx_resp = client.post(
        "/models/deploy",
        json={"model_id": "qwen2.5-coder-32b-q4_k_m", "context_length": 4096},
    )
    assert explicit_ctx_resp.status_code == 200
    assert explicit_ctx_resp.json()["context_length"] == 4096
    assert any("--health-timeout 180" in code for code in executed)
    assert store.get_deploy_lock(session.session_id) is store.get_deploy_lock(session.session_id)


def test_parse_last_json_object_and_multiline_dynamic_ctx_deploy() -> None:
    from app.routers.models import _parse_last_json_object

    multiline_stdout = (
        "[start_llama_server] probing GPU VRAM...\n"
        '{"not": "final", "nested": {"k": 1}}\n'
        "{\n"
        '  "ok": true,\n'
        '  "pid": 4321,\n'
        '  "dynamic_ctx": 5120,\n'
        '  "nested": {"inner": 2},\n'
        '  "base_url": "http://127.0.0.1:8080"\n'
        "}\n"
    )
    parsed = _parse_last_json_object(multiline_stdout)
    assert parsed["dynamic_ctx"] == 5120
    assert parsed["pid"] == 4321
    assert parsed["nested"] == {"inner": 2}
    assert _parse_last_json_object("no json here\n{broken") == {}

    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
        llama_server_base_url="http://127.0.0.1:8080",
    )
    store = SessionStore()
    session = store.create_session(
        user=UserProfile(id="u-ml", email="ml@example.com", name="Multiline"),
        access_token="ya29.ml",
    )
    session.runtime_session_id = "colab-rt-ml"
    session.runtime_state = "running"
    session.gpu = parse_nvidia_smi_output("Tesla T4, 15360, 14900")

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://colaboratory.googleapis.com/mcp":
            body = json.loads(request.content.decode("utf-8"))
            code = body["params"]["arguments"].get("code", "")
            if "start_llama_server.py" in code and "--stop" not in code:
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "stdout": "[llama] starting\n"
                            + json.dumps(
                                {
                                    "ok": True,
                                    "pid": 999,
                                    "dynamic_ctx": 5120,
                                    "base_url": "http://127.0.0.1:8080",
                                },
                                indent=2,
                            )
                            + "\n",
                            "stderr": "",
                        },
                    },
                )
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": '{"ok": true}', "stderr": ""}},
            )
        if str(request.url) == "http://127.0.0.1:8080/health":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404)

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

    resp = client.post(
        "/models/deploy",
        json={"model_id": "qwen2.5-coder-7b-q4_k_m", "context_length": 8192},
    )
    assert resp.status_code == 200
    assert resp.json()["context_length"] == 5120


def test_deploy_refreshes_activity_and_handles_mid_deploy_runtime_stop(monkeypatch) -> None:
    import asyncio
    import time
    import app.routers.models as models_router

    monkeypatch.setattr(models_router, "DEPLOY_ACTIVITY_KEEPALIVE_INTERVAL_SECONDS", 0.05)

    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
        llama_server_base_url="http://127.0.0.1:8080",
    )
    store = SessionStore()
    session = store.create_session(
        user=UserProfile(id="u-race", email="race@example.com", name="Race"),
        access_token="ya29.race",
    )
    session.runtime_session_id = "runtimes/rt-race/sessions/s1"
    session.runtime_state = "warning_25m"
    session.warning_active = True
    session.gpu = parse_nvidia_smi_output("Tesla T4, 15360, 14900")
    stale_ts = time.time() - 1600
    session.last_activity_ts = stale_ts

    touched_calls: list[str] = []
    seen_sids: list[object] = []

    async def fake_touch_activity_file(**kwargs):
        seen_sids.append(kwargs.get("runtime_session_id"))
        touched_calls.append(str(kwargs.get("runtime_session_id")))

    async def slow_download_then_ok(**kwargs):
        seen_sids.append(kwargs.get("runtime_session_id"))
        await asyncio.sleep(0.14)
        from app.services.colab_bridge import ColabExecutionResult

        cmd = str(kwargs.get("command", ""))
        if "start_llama_server.py" in cmd:
            return ColabExecutionResult(
                status="ok",
                stdout=json.dumps({"ok": True, "dynamic_ctx": 4096}, indent=2),
                stderr="",
                exit_code=0,
            )
        return ColabExecutionResult(status="ok", stdout='{"ok": true}', stderr="", exit_code=0)

    def health_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "http://127.0.0.1:8080/health":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404)

    bridge = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(health_handler)),
    )
    monkeypatch.setattr(bridge, "touch_activity_file", fake_touch_activity_file)
    monkeypatch.setattr(bridge, "execute_shell", slow_download_then_ok)

    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_colab_bridge] = lambda: bridge
    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    ok_resp = client.post(
        "/models/deploy",
        json={"model_id": "qwen2.5-coder-7b-q4_k_m", "context_length": 8192},
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["context_length"] == 4096
    assert session.last_activity_ts > stale_ts
    assert session.warning_active is False
    assert session.runtime_state == "running"
    assert len(touched_calls) >= 2  # initial stale touch + periodic keepalive during download

    # Now simulate /runtime/stop (or 30m watchdog) clearing runtime_session_id mid-deploy
    session.active_model_id = None
    session.llama_server_healthy = False

    async def clear_runtime_mid_download(**kwargs):
        seen_sids.append(kwargs.get("runtime_session_id"))
        session.runtime_session_id = None
        session.runtime_state = "disconnected"
        session.gpu = None
        from app.services.colab_bridge import ColabExecutionResult

        return ColabExecutionResult(status="ok", stdout='{"ok": true}', stderr="", exit_code=0)

    seen_sids.clear()
    monkeypatch.setattr(bridge, "execute_shell", clear_runtime_mid_download)
    conflict_resp = client.post(
        "/models/deploy",
        json={"model_id": "qwen2.5-coder-7b-q4_k_m", "context_length": 8192},
    )
    assert conflict_resp.status_code == 409
    assert all(isinstance(sid, str) and sid for sid in seen_sids)
    assert session.active_model_id is None
    assert session.llama_server_healthy is False


def test_provision_llama_server_skips_nightly_tag_and_cudart_archive(tmp_path, monkeypatch) -> None:
    import io
    import tarfile
    import runtime_scripts.start_llama_server as sls

    monkeypatch.setattr(sls.platform, "system", lambda: "Linux")
    monkeypatch.setattr(sls.platform, "machine", lambda: "x86_64")

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
        exe_data = b"#!/bin/sh\necho ok\n"
        info = tarfile.TarInfo("build/bin/llama-server")
        info.size = len(exe_data)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(exe_data))
        so_data = b"\x7fELF"
        so_info = tarfile.TarInfo("build/bin/libllama.so.0.0.1")
        so_info.size = len(so_data)
        tf.addfile(so_info, io.BytesIO(so_data))
        sym_info = tarfile.TarInfo("build/bin/libllama.so.0")
        sym_info.type = tarfile.SYMTYPE
        sym_info.linkname = "libllama.so.0.0.1"
        tf.addfile(sym_info)

    tar_bytes = tar_buf.getvalue()
    releases_payload = [
        {
            "tag_name": "v1.1.1",
            "assets": [
                {
                    "name": "nightly-tag.txt",
                    "browser_download_url": "https://github.com/ggml-org/llama.cpp/releases/download/v1.1.1/nightly-tag.txt",
                }
            ],
        },
        {
            "tag_name": "b13065",
            "assets": [
                {
                    "name": "cudart-llama-b13065-bin-ubuntu-cuda-12.8-x64.tar.gz",
                    "browser_download_url": "https://github.com/ggml-org/llama.cpp/releases/download/b13065/cudart-llama-b13065-bin-ubuntu-cuda-12.8-x64.tar.gz",
                },
                {
                    "name": "llama-b13065-bin-ubuntu-cuda-12.8-x64.tar.gz",
                    "browser_download_url": "https://github.com/ggml-org/llama.cpp/releases/download/b13065/llama-b13065-bin-ubuntu-cuda-12.8-x64.tar.gz",
                },
            ],
        },
    ]

    downloaded_urls: list[str] = []

    class _Resp:
        def __init__(self, raw: bytes) -> None:
            self._bio = io.BytesIO(raw)

        def read(self, n: int = -1) -> bytes:
            return self._bio.read(n)

        def __enter__(self) -> "_Resp":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    class _Opener:
        def open(self, req, timeout: float = 30.0) -> _Resp:
            url = req.full_url if hasattr(req, "full_url") else str(req)
            downloaded_urls.append(url)
            if "api.github.com" in url:
                return _Resp(json.dumps(releases_payload).encode("utf-8"))
            return _Resp(tar_bytes)

    monkeypatch.setattr(sls, "_build_release_opener", lambda: _Opener())

    bin_path = sls.provision_llama_server_binary(install_dir=tmp_path / "bin")
    assert downloaded_urls[0] == sls.LLAMA_CPP_RELEASES_API
    assert downloaded_urls[1].endswith("/llama-b13065-bin-ubuntu-cuda-12.8-x64.tar.gz")
    assert bin_path.endswith("llama-server")
    assert (tmp_path / "bin" / "llama-server").is_file()
    assert (tmp_path / "bin" / "libllama.so.0").exists()


def _make_tar_gz(entries: dict[str, bytes], symlinks: dict[str, str] | None = None) -> bytes:
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(data))
        for link_name, target_name in (symlinks or {}).items():
            sym = tarfile.TarInfo(link_name)
            sym.type = tarfile.SYMTYPE
            sym.linkname = target_name
            tf.addfile(sym)
    return buf.getvalue()


def test_provision_llama_server_matches_driver_cuda_extracts_cudart_and_repairs_bin(
    tmp_path, monkeypatch
) -> None:
    import io
    import runtime_scripts.start_llama_server as sls

    monkeypatch.setattr(sls.platform, "system", lambda: "Linux")
    monkeypatch.setattr(sls.platform, "machine", lambda: "x86_64")

    def fake_nvidia_smi_run(cmd, **_kwargs):  # type: ignore[no-untyped-def]
        class Proc:
            returncode = 0
            stdout = "NVIDIA-SMI 560.35.03  Driver Version: 560.35.03  CUDA Version: 12.6\n"
            stderr = ""

        assert cmd == ["nvidia-smi"]
        return Proc()

    monkeypatch.setattr(sls.subprocess, "run", fake_nvidia_smi_run)
    assert sls._detect_driver_cuda_version() == (12, 6)

    llama_tar = _make_tar_gz(
        {
            "build/bin/llama-server": b"#!/bin/sh\necho ok\n",
            "build/bin/libggml-cuda.so": b"\x7fELF",
        }
    )
    cudart_tar = _make_tar_gz(
        {"build/bin/libcudart.so.12.8.90": b"\x7fELF"},
        symlinks={"build/bin/libcudart.so.12": "libcudart.so.12.8.90"},
    )

    releases_payload = [
        {
            "tag_name": "b13171",
            "assets": [
                {
                    "name": "llama-b13171-bin-ubuntu-cuda-13.5-x64.tar.gz",
                    "browser_download_url": "https://github.com/ggml-org/llama.cpp/releases/download/b13171/llama-b13171-bin-ubuntu-cuda-13.5-x64.tar.gz",
                },
                {
                    "name": "cudart-llama-b13171-bin-ubuntu-cuda-13.5-x64.tar.gz",
                    "browser_download_url": "https://github.com/ggml-org/llama.cpp/releases/download/b13171/cudart-llama-b13171-bin-ubuntu-cuda-13.5-x64.tar.gz",
                },
                {
                    "name": "llama-b13171-bin-ubuntu-cuda-12.8-x64.tar.gz",
                    "browser_download_url": "https://github.com/ggml-org/llama.cpp/releases/download/b13171/llama-b13171-bin-ubuntu-cuda-12.8-x64.tar.gz",
                },
                {
                    "name": "cudart-llama-b13171-bin-ubuntu-cuda-12.8-x64.tar.gz",
                    "browser_download_url": "https://github.com/ggml-org/llama.cpp/releases/download/b13171/cudart-llama-b13171-bin-ubuntu-cuda-12.8-x64.tar.gz",
                },
                {
                    "name": "llama-b13171-bin-ubuntu-x64.tar.gz",
                    "browser_download_url": "https://github.com/ggml-org/llama.cpp/releases/download/b13171/llama-b13171-bin-ubuntu-x64.tar.gz",
                },
            ],
        }
    ]

    downloaded_urls: list[str] = []

    class _Resp:
        def __init__(self, raw: bytes) -> None:
            self._bio = io.BytesIO(raw)

        def read(self, n: int = -1) -> bytes:
            return self._bio.read(n)

        def __enter__(self) -> "_Resp":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    class _Opener:
        def open(self, req, timeout: float = 30.0) -> _Resp:
            url = req.full_url if hasattr(req, "full_url") else str(req)
            downloaded_urls.append(url)
            if "api.github.com" in url:
                return _Resp(json.dumps(releases_payload).encode("utf-8"))
            if "cudart-" in url:
                return _Resp(cudart_tar)
            return _Resp(llama_tar)

    monkeypatch.setattr(sls, "_build_release_opener", lambda: _Opener())

    bin_dir = tmp_path / "bin"
    bin_path = sls.provision_llama_server_binary(install_dir=bin_dir)
    assert bin_path == str(bin_dir / "llama-server")
    assert downloaded_urls == [
        sls.LLAMA_CPP_RELEASES_API,
        "https://github.com/ggml-org/llama.cpp/releases/download/b13171/llama-b13171-bin-ubuntu-cuda-12.8-x64.tar.gz",
        "https://github.com/ggml-org/llama.cpp/releases/download/b13171/cudart-llama-b13171-bin-ubuntu-cuda-12.8-x64.tar.gz",
    ]
    assert (bin_dir / "llama-server").is_file()
    assert (bin_dir / "libggml-cuda.so").is_file()
    assert (bin_dir / "libcudart.so.12.8.90").is_file()
    assert (bin_dir / "libcudart.so.12").exists()

    # Now test ensure_llama_server_binary repairing an existing bin_dir missing libcudart.so*
    repair_dir = tmp_path / "repair_bin"
    repair_dir.mkdir()
    repair_exe = repair_dir / "llama-server"
    repair_exe.write_bytes(b"#!/bin/sh\necho ok\n")
    repair_exe.chmod(0o755)
    (repair_dir / "libggml-cuda.so").write_bytes(b"\x7fELF")

    monkeypatch.setattr(sls, "find_llama_server_binary", lambda explicit=None: str(repair_exe))

    def fake_run_ldd_and_smi(cmd, **_kwargs):  # type: ignore[no-untyped-def]
        class Proc:
            returncode = 0
            stderr = ""
            stdout = (
                "NVIDIA-SMI 560.35.03  CUDA Version: 12.6\n"
                if cmd == ["nvidia-smi"]
                else "\tlibcudart.so.12 => not found\n"
            )

        return Proc()

    monkeypatch.setattr(sls.subprocess, "run", fake_run_ldd_and_smi)
    downloaded_urls.clear()

    repaired_bin = sls.ensure_llama_server_binary()
    assert repaired_bin == str(repair_exe)
    assert (repair_dir / "libcudart.so.12").exists()
    assert len(downloaded_urls) == 3


def test_deploy_surfaces_start_json_error_with_log_tail_when_stderr_nonempty() -> None:
    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
        llama_server_base_url="http://127.0.0.1:8080",
    )
    store = SessionStore()
    session = store.create_session(
        user=UserProfile(id="u-err", email="err@example.com", name="Err User"),
        access_token="ya29.err-token",
    )
    session.runtime_session_id = "colab-rt-err"
    session.runtime_state = "running"
    session.gpu = parse_nvidia_smi_output("Tesla T4, 15360, 14900")

    detailed_error = (
        "llama-server exited prematurely with code 127 before becoming healthy.\n"
        "--- /tmp/llama_server.log (tail) ---\n"
        "error while loading shared libraries: libcudart.so.12: cannot open shared object file"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://colaboratory.googleapis.com/mcp":
            body = json.loads(request.content.decode("utf-8"))
            code = body["params"]["arguments"].get("code", "")
            if "start_llama_server.py" in code:
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "stdout": json.dumps({"ok": False, "error": detailed_error}, indent=2) + "\n",
                            "stderr": "[start_llama_server] Launching isolated OS process...\n"
                            "[start_llama_server] Health verification failed; cleaning up.\n",
                            "exit_code": 1,
                        },
                    },
                )
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": '{"ok": true}', "stderr": "", "exit_code": 0}},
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
    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    resp = client.post(
        "/models/deploy",
        json={"model_id": "deepseek-r1-distill-qwen-7b-q4_k_m", "context_length": 8192},
    )
    assert resp.status_code == 502
    detail = resp.json()["detail"]
    assert "libcudart.so.12" in detail
    assert "/tmp/llama_server.log" in detail


def test_deploy_surfaces_download_json_error_when_stderr_has_progress_logs() -> None:
    for hf_token in ("", "hf_test_tok"):
        settings = Settings(
            frontend_origin="http://localhost:3000",
            allowed_origins="http://localhost:3000",
            llama_server_base_url="http://127.0.0.1:8080",
            hf_token=hf_token,
        )
        store = SessionStore()
        session = store.create_session(
            user=UserProfile(id="u-dl-err", email="dlerr@example.com", name="DL Err"),
            access_token="ya29.dl-err-token",
        )
        session.runtime_session_id = "colab-rt-dl-err"
        session.runtime_state = "running"
        session.gpu = parse_nvidia_smi_output("Tesla T4, 15360, 14900")

        dl_error = "Insufficient free disk space on /content/models: need 5.20 GB, have 1.10 GB."

        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == "https://colaboratory.googleapis.com/mcp":
                body = json.loads(request.content.decode("utf-8"))
                code = body["params"]["arguments"].get("code", "")
                if "download_model.py" in code:
                    return httpx.Response(
                        200,
                        json={
                            "jsonrpc": "2.0",
                            "id": body["id"],
                            "result": {
                                "stdout": json.dumps({"ok": False, "error": dl_error}, indent=2) + "\n",
                                "stderr": "[download_model] Resolving repo metadata...\n"
                                "[download_model] Downloading 4.68 GB...\n",
                                "exit_code": 1,
                            },
                        },
                    )
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": body["id"], "result": {"stdout": '{"ok": true}', "stderr": "", "exit_code": 0}},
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
        client = TestClient(app)
        client.cookies.set("colab_agent_sid", session.session_id)

        resp = client.post(
            "/models/deploy",
            json={"model_id": "deepseek-r1-distill-qwen-7b-q4_k_m", "context_length": 8192},
        )
        assert resp.status_code == 502
        detail = resp.json()["detail"]
        assert dl_error in detail
        assert "Resolving repo metadata" not in detail
