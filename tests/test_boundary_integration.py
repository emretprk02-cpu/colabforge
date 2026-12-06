from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ValidationError
from starlette.websockets import WebSocketDisconnect

from app.config import Settings, get_settings
from app.main import create_app
from app.routers.auth import get_oauth_http_client
from app.routers.ws import get_agent_engine
from app.schemas.auth import UserProfile
from app.schemas.runtime import GpuInfo
from app.schemas.ws import (
    CellExecutionStartEvent,
    ToolApprovalRequestEvent,
    ToolApprovalResponseEvent,
    UserPromptEvent,
)
from app.services.agent_engine import AgentEngine
from app.services.colab_bridge import ColabBridge, ColabExecutionResult, get_colab_bridge
from app.services.model_catalog import (
    CUDA_OVERHEAD_GB,
    MODEL_CATALOG,
    calculate_required_vram_gb,
    evaluate_model_entry,
    get_compatible_models,
)
from app.services.sandbox import (
    SandboxViolationError,
    canonicalize_colab_path,
    code_mutates_drive,
    evaluate_path_access,
)
from app.services.session_store import SessionData, SessionStore, get_session_store
from app.services.ws_manager import WebSocketManager, get_ws_manager
from runtime_scripts import download_model, start_llama_server, watchdog_daemon


def _sse_bytes(chunks: list[dict[str, Any]]) -> bytes:
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


# =============================================================================
# 1. VRAM Boundary & HTTP 422 Enforcement + NVMe / Dynamic Context Boundaries
# =============================================================================


def test_vram_boundary_formula_and_http_422_deploy_gate() -> None:
    """
    Verify exact VRAM formula (weight + kv_q8_0 + 1.5), exact threshold boundary
    (<= compatible, -0.01 locked), and HTTP 422 rejection on insufficient VRAM or no GPU.
    """
    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
        llama_server_base_url="http://127.0.0.1:8080",
    )
    store = SessionStore()
    session = store.create_session(
        user=UserProfile(id="qa-u1", email="qa1@example.com", name="QA User 1"),
        access_token="ya29.qa-token",
    )

    bridge_called = {"exec": 0}

    class GuardBridge(ColabBridge):
        async def execute_shell(self, **kwargs: Any) -> ColabExecutionResult:
            bridge_called["exec"] += 1
            return ColabExecutionResult(status="ok", stdout='{"ok": true}', exit_code=0)

        async def check_llama_server_health(self, llama_server_url: str) -> bool:
            return True

    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_colab_bridge] = lambda: GuardBridge(settings=settings)

    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    # 1) Formula verification + exact boundary on every catalog model
    for spec in MODEL_CATALOG:
        expected_req = round(spec.model_weight_gb + spec.kv_cache_q8_0_gb + CUDA_OVERHEAD_GB, 2)
        assert calculate_required_vram_gb(spec.model_weight_gb, spec.kv_cache_q8_0_gb) == expected_req
        assert evaluate_model_entry(spec, expected_req).compatible is True
        locked_entry = evaluate_model_entry(spec, round(expected_req - 0.01, 2))
        assert locked_entry.compatible is False
        assert locked_entry.locked_reason is not None

    # 2) Deploying without active GPU runtime -> HTTP 422
    no_gpu_resp = client.post("/models/deploy", json={"model_id": "qwen2.5-coder-7b-q4_k_m"})
    assert no_gpu_resp.status_code == 422
    assert bridge_called["exec"] == 0

    # 3) Unknown model -> HTTP 404
    unknown_resp = client.post("/models/deploy", json={"model_id": "non-existent-model"})
    assert unknown_resp.status_code == 404

    # 4) Active T4 (15.0 GB): 70B (50.42 GB) and 32B (24.95 GB) MUST fail with HTTP 422
    session.runtime_session_id = "colab-t4-qa"
    session.runtime_state = "running"
    session.gpu = GpuInfo(
        name="Tesla T4",
        vram_total_mb=15360,
        vram_free_mb=14848,
        vram_total_gb=15.0,
        vram_free_gb=14.5,
        vram_used_gb=0.5,
        vram_tier="16GB_CLASS",
    )

    compat_resp = client.get("/models/compatible")
    assert compat_resp.status_code == 200
    compat_map = {m["id"]: m["compatible"] for m in compat_resp.json()["models"]}
    assert compat_map["qwen2.5-coder-7b-q4_k_m"] is True
    assert compat_map["qwen2.5-coder-14b-q4_k_m"] is True
    assert compat_map["qwen2.5-coder-14b-q8_0"] is False
    assert compat_map["qwen2.5-coder-32b-q4_k_m"] is False
    assert compat_map["llama-3.3-70b-instruct-q4_k_m"] is False

    for locked_id in (
        "qwen2.5-coder-14b-q8_0",
        "qwen2.5-coder-32b-q4_k_m",
        "llama-3.3-70b-instruct-q4_k_m",
    ):
        resp = client.post("/models/deploy", json={"model_id": locked_id})
        assert resp.status_code == 422, f"Expected 422 for locked model {locked_id}"
    assert bridge_called["exec"] == 0

    # 5) Query override vram_gb=80.0 unlocks all catalog models
    a100_catalog = get_compatible_models(80.0, gpu_name="NVIDIA A100-SXM4-80GB")
    assert all(m.compatible for m in a100_catalog.models)


def test_runtime_scripts_vram_and_nvme_boundaries() -> None:
    """Verify start_llama_server dynamic ctx OOM guard and download_model Drive block."""
    # Insufficient free VRAM raises InsufficientVRAMError
    with pytest.raises(start_llama_server.InsufficientVRAMError):
        start_llama_server.calculate_dynamic_ctx(free_vram_gb=10.0, model_weight_gb=9.5)

    # Healthy free VRAM computes 1024-aligned context in [2048, 32768]
    plan = start_llama_server.calculate_dynamic_ctx(free_vram_gb=22.49, model_weight_gb=8.99)
    assert 2048 <= plan.dynamic_ctx <= 32768
    assert plan.dynamic_ctx % 1024 == 0
    assert plan.vram_headroom_after_gb >= 0.0

    # download_model strictly refuses Google Drive destinations and filename traversal
    for drive_dest in ("/content/drive", "/content/drive/MyDrive/models", "/content/drive/../drive/x"):
        with pytest.raises(ValueError):
            download_model.validate_local_nvme_dest(drive_dest)

    with pytest.raises(ValueError):
        download_model.validate_repo_and_filename("Qwen/Repo", "../evil.gguf")

    clean_repo, repo_file, local_name = download_model.validate_repo_and_filename(
        "Qwen/Qwen2.5-Coder-7B-Instruct-GGUF",
        "qwen2.5-coder-7b-instruct-q4_k_m.gguf",
    )
    assert clean_repo == "Qwen/Qwen2.5-Coder-7B-Instruct-GGUF"
    assert repo_file == "qwen2.5-coder-7b-instruct-q4_k_m.gguf"
    assert local_name == "qwen2.5-coder-7b-instruct-q4_k_m.gguf"


# =============================================================================
# 2. 10-Turn Autonomous Limit (MAX_AUTONOMOUS_TURNS = 10)
# =============================================================================


@pytest.mark.asyncio
async def test_autonomous_agent_hard_stops_at_10_turns() -> None:
    """Verify MAX_AUTONOMOUS_TURNS=10 default, >10 config rejection, and hard stop at turn 10."""
    assert Settings().max_autonomous_turns == 10
    with pytest.raises(ValidationError):
        Settings(max_autonomous_turns=11)

    settings = Settings(max_autonomous_turns=10, cell_execution_timeout_seconds=300)
    llm_turns_requested = {"count": 0}

    def perpetual_tool_stream(request: httpx.Request) -> httpx.Response:
        llm_turns_requested["count"] += 1
        sse = _sse_bytes(
            [
                {
                    "choices": [
                        {
                            "delta": {
                                "content": f"Turn {llm_turns_requested['count']} executing.",
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": f"call_{llm_turns_requested['count']}",
                                        "type": "function",
                                        "function": {
                                            "name": "execute_python_cell",
                                            "arguments": json.dumps(
                                                {"code": "print('step')", "cell_index": 0}
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }
            ]
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)

    class CountingBridge(ColabBridge):
        def __init__(self) -> None:
            super().__init__(settings=settings)
            self.exec_count = 0

        async def execute_code(self, **kwargs: Any) -> ColabExecutionResult:
            self.exec_count += 1
            return ColabExecutionResult(status="ok", stdout="step\n", exit_code=0, duration_ms=4)

    bridge = CountingBridge()
    engine = AgentEngine(
        settings=settings,
        colab_bridge=bridge,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(perpetual_tool_stream)),
    )
    session = SessionData(
        session_id="sid-10turns",
        user=UserProfile(id="u10", email="u10@example.com", name="Ten Turns"),
        access_token="tok",
        runtime_session_id="rt-10",
        runtime_state="running",
    )

    events: list[BaseModel] = []

    async def emit(ev: BaseModel) -> None:
        events.append(ev)

    async def never_called_approval(req: ToolApprovalRequestEvent) -> ToolApprovalResponseEvent:
        raise AssertionError(f"Unexpected approval request in autonomous workspace mode: {req}")

    await engine.run_prompt(
        session=session,
        prompt_event=UserPromptEvent(
            prompt="Keep iterating",
            model_id="qwen2.5-coder-7b-q4_k_m",
            thinking_mode=False,
            autonomy_mode="autonomous",
        ),
        emit=emit,
        request_approval=never_called_approval,
    )

    assert llm_turns_requested["count"] == 10
    assert bridge.exec_count == 10

    errors = [e for e in events if getattr(e, "type", "") == "error"]
    assert any(getattr(e, "code", "") == "max_turns_reached" for e in errors)

    final_msgs = [
        e for e in events if getattr(e, "type", "") == "assistant_message" and getattr(e, "done", False)
    ]
    assert len(final_msgs) == 1
    assert getattr(final_msgs[0], "turn_count") == 10
    assert getattr(final_msgs[0], "max_turns") == 10


# =============================================================================
# 3. 5-Minute (300s) Cell Execution Timeout Boundary
# =============================================================================


@pytest.mark.asyncio
async def test_cell_execution_300s_timeout_config_and_enforcement() -> None:
    """Verify default 300s timeout, >300s config rejection, and hard timeout handling."""
    assert Settings().cell_execution_timeout_seconds == 300
    assert (
        CellExecutionStartEvent(
            execution_id="e1", turn_id="t1", cell_index=0, code="print(1)"
        ).timeout_seconds
        == 300
    )
    with pytest.raises(ValidationError):
        Settings(cell_execution_timeout_seconds=301)

    # Verify ColabBridge.execute_code enforces timeout_seconds directly
    short_settings = Settings(cell_execution_timeout_seconds=1, max_autonomous_turns=1)

    class HangingBridge(ColabBridge):
        async def _call_mcp_tool(self, **kwargs: Any) -> dict[str, Any]:
            await asyncio.sleep(5.0)
            return {"stdout": "never", "exit_code": 0}

    hanging_bridge = HangingBridge(settings=short_settings)
    bridge_res = await hanging_bridge.execute_code(
        access_token="tok",
        runtime_session_id="rt-hang",
        code="import time; time.sleep(999)",
        timeout_seconds=1,
    )
    assert bridge_res.status == "timeout"
    assert bridge_res.timed_out is True
    assert bridge_res.exit_code == -1

    # Verify AgentEngine emits cell_execution_start (with timeout_seconds) and timed-out result
    def single_cell_stream(request: httpx.Request) -> httpx.Response:
        sse = _sse_bytes(
            [
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_hang",
                                        "type": "function",
                                        "function": {
                                            "name": "execute_python_cell",
                                            "arguments": json.dumps(
                                                {"code": "while True: pass", "cell_index": 2}
                                            ),
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                }
            ]
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)

    engine = AgentEngine(
        settings=short_settings,
        colab_bridge=hanging_bridge,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(single_cell_stream)),
    )
    session = SessionData(
        session_id="sid-timeout",
        user=UserProfile(id="ut", email="ut@example.com", name="Timeout User"),
        access_token="tok",
        runtime_session_id="rt-hang",
        runtime_state="running",
    )

    events: list[BaseModel] = []

    async def emit(ev: BaseModel) -> None:
        events.append(ev)

    async def approve(req: ToolApprovalRequestEvent) -> ToolApprovalResponseEvent:
        return ToolApprovalResponseEvent(request_id=req.request_id, approved=True)

    await engine.run_prompt(
        session=session,
        prompt_event=UserPromptEvent(
            prompt="Run infinite loop",
            model_id="qwen2.5-coder-7b-q4_k_m",
            thinking_mode=False,
            autonomy_mode="autonomous",
        ),
        emit=emit,
        request_approval=approve,
    )

    starts = [e for e in events if getattr(e, "type", "") == "cell_execution_start"]
    results = [e for e in events if getattr(e, "type", "") == "cell_execution_result"]
    assert len(starts) == 1
    assert getattr(starts[0], "cell_index") == 2
    assert getattr(starts[0], "timeout_seconds") == 1
    assert len(results) == 1
    assert getattr(results[0], "status") == "timeout"
    assert getattr(results[0], "timed_out") is True
    assert getattr(results[0], "exit_code") == -1


# =============================================================================
# 4. Watchdog 25m Warning / Extend Reset / 30m Auto-Close + runtime.unassign()
# =============================================================================


def test_watchdog_state_machine_autosave_unassign_and_backend_e2e(tmp_path: Path) -> None:
    """
    End-to-end verification of the 25m warning (1500s), activity reset, 30m shutdown (1800s),
    workspace/log autosave, google.colab.runtime.unassign(), and backend WS broadcast.
    """
    # 1) Pure watchdog state transitions at exact boundaries
    d0 = watchdog_daemon.evaluate_watchdog_state(0, warning_sent=False)
    assert d0.action == "none" and d0.remaining_seconds == 1800

    d1499 = watchdog_daemon.evaluate_watchdog_state(1499, warning_sent=False)
    assert d1499.action == "none" and d1499.remaining_seconds == 301

    d1500 = watchdog_daemon.evaluate_watchdog_state(1500, warning_sent=False)
    assert d1500.action == "warn_25m"
    assert d1500.remaining_seconds == 300
    assert d1500.next_warning_sent is True

    # Already warned at 1515s -> no duplicate warning spam
    d1515 = watchdog_daemon.evaluate_watchdog_state(1515, warning_sent=True)
    assert d1515.action == "none" and d1515.next_warning_sent is True

    # User extends session -> idle resets to 5s -> warning resets
    d_reset = watchdog_daemon.evaluate_watchdog_state(5, warning_sent=True)
    assert d_reset.action == "reset_warning" and d_reset.next_warning_sent is False

    # 30 minutes (1800s) -> auto-shutdown
    d1800 = watchdog_daemon.evaluate_watchdog_state(1800, warning_sent=True)
    assert d1800.action == "shutdown_30m" and d1800.remaining_seconds == 0

    # 2) Atomic /tmp/agent_last_activity.ts read/write
    activity_file = tmp_path / "agent_last_activity.ts"
    written_ts = watchdog_daemon.touch_activity_file(activity_file, timestamp=1700000123.5)
    assert written_ts == pytest.approx(1700000123.5)
    assert watchdog_daemon.read_last_activity_ts(activity_file, initialize_if_missing=False) == pytest.approx(
        1700000123.5
    )

    # 3) Autosave notebooks + workspace snapshot + consolidated shutdown log
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir()
    nb_file = ws_dir / "experiment.ipynb"
    nb_file.write_text(json.dumps({"cells": [], "nbformat": 4, "nbformat_minor": 5}), encoding="utf-8")
    llama_log = tmp_path / "llama_server.log"
    llama_log.write_text("llama-server started cleanly\n", encoding="utf-8")
    wd_log = tmp_path / "agent_watchdog.log"
    wd_log.write_text("watchdog active\n", encoding="utf-8")

    artifacts = watchdog_daemon.save_workspace_and_logs(
        autosave_dir=tmp_path / "autosave",
        workspace_dir=ws_dir,
        llama_log_file=llama_log,
        watchdog_log_file=wd_log,
    )
    assert artifacts.notebook_count == 1
    assert artifacts.saved_notebook_path is not None
    assert Path(artifacts.saved_notebook_path).is_file()
    assert Path(artifacts.saved_log_path).is_file()
    log_text = Path(artifacts.saved_log_path).read_text(encoding="utf-8")
    assert "llama-server started cleanly" in log_text
    assert "watchdog active" in log_text

    # 4) Verify unassign_colab_runtime() calls from google.colab import runtime; runtime.unassign()
    unassigned = {"called": False}
    google_pkg = types.ModuleType("google")
    colab_pkg = types.ModuleType("google.colab")
    runtime_mod = types.ModuleType("google.colab.runtime")

    def _record_unassign() -> None:
        unassigned["called"] = True

    runtime_mod.unassign = _record_unassign  # type: ignore[attr-defined]
    colab_pkg.runtime = runtime_mod  # type: ignore[attr-defined]
    google_pkg.colab = colab_pkg  # type: ignore[attr-defined]

    saved_mods = {
        k: sys.modules.get(k) for k in ("google", "google.colab", "google.colab.runtime")
    }
    try:
        sys.modules["google"] = google_pkg
        sys.modules["google.colab"] = colab_pkg
        sys.modules["google.colab.runtime"] = runtime_mod
        assert watchdog_daemon.unassign_colab_runtime() is True
        assert unassigned["called"] is True
    finally:
        for k, v in saved_mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v

    # 5) Full backend + WebSocket integration for 25m warning -> extend -> 30m auto_closed
    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
        watchdog_shared_secret="qa-watchdog-secret-999",
    )
    store = SessionStore()
    ws_manager = WebSocketManager()
    session = store.create_session(
        user=UserProfile(id="u-wd", email="wd@example.com", name="WD User"),
        access_token="tok-wd",
    )
    session.runtime_session_id = "rt-wd-1"
    session.runtime_state = "running"
    session.gpu = GpuInfo(
        name="NVIDIA L4",
        vram_total_mb=23034,
        vram_free_mb=22450,
        vram_total_gb=22.49,
        vram_free_gb=21.92,
        vram_used_gb=0.57,
        vram_tier="24GB_CLASS",
    )

    touched_timestamps: list[float] = []

    class ActivityTrackingBridge(ColabBridge):
        async def touch_activity_file(self, **kwargs: Any) -> None:
            touched_timestamps.append(float(kwargs["timestamp"]))

        async def check_llama_server_health(self, llama_server_url: str) -> bool:
            return True

    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_ws_manager] = lambda: ws_manager
    app.dependency_overrides[get_colab_bridge] = lambda: ActivityTrackingBridge(settings=settings)

    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    # Missing secret -> 401
    unauth = client.post(
        "/runtime/idle-signal",
        json={"event": "idle_warning_25m", "idle_seconds": 1500, "remaining_seconds": 300},
    )
    assert unauth.status_code == 401

    with client.websocket_connect("/ws/agent") as ws:
        # 25m warning arrives from watchdog_daemon
        warn_res = client.post(
            "/runtime/idle-signal",
            json={"event": "idle_warning_25m", "idle_seconds": 1500, "remaining_seconds": 300},
            headers={"X-Watchdog-Secret": "qa-watchdog-secret-999"},
        )
        assert warn_res.status_code == 200
        assert warn_res.json()["broadcasted_clients"] == 1
        ws_warn = ws.receive_json()
        assert ws_warn["type"] == "idle_warning_25m"
        assert ws_warn["idle_seconds"] == 1500
        assert ws_warn["remaining_seconds"] == 300

        st_warn = client.get("/runtime/status").json()
        assert st_warn["state"] == "warning_25m"
        assert st_warn["warning_active"] is True

        # User clicks [Süreyi Uzat] via REST heartbeat
        hb = client.post("/runtime/heartbeat", json={"source": "extend_button"})
        assert hb.status_code == 200
        assert hb.json()["idle_seconds"] == 0
        assert hb.json()["remaining_seconds"] == 1800
        assert len(touched_timestamps) == 1
        ws_metrics = ws.receive_json()
        assert ws_metrics["type"] == "runtime_metrics"
        assert ws_metrics["remaining_seconds"] == 1800

        st_running = client.get("/runtime/status").json()
        assert st_running["state"] == "running"
        assert st_running["warning_active"] is False

        # 30m auto-close arrives from watchdog_daemon with real autosave paths
        close_res = client.post(
            "/runtime/idle-signal",
            json={
                "event": "runtime_auto_closed",
                "idle_seconds": 1800,
                "remaining_seconds": 0,
                "saved_notebook_path": artifacts.saved_notebook_path,
                "saved_log_path": artifacts.saved_log_path,
                "reason": "30-minute inactivity watchdog timeout",
            },
            headers={"X-Watchdog-Secret": "qa-watchdog-secret-999"},
        )
        assert close_res.status_code == 200
        ws_close = ws.receive_json()
        assert ws_close["type"] == "runtime_auto_closed"
        assert ws_close["idle_seconds"] == 1800
        assert ws_close["saved_notebook_path"] == artifacts.saved_notebook_path
        assert ws_close["saved_log_path"] == artifacts.saved_log_path

    st_closed = client.get("/runtime/status").json()
    assert st_closed["state"] == "auto_closed"
    assert st_closed["session_id"] is None
    assert st_closed["llama_server_healthy"] is False


# =============================================================================
# 5. Sandbox Path Traversal Block & Mandatory /content/drive Protection Lock
# =============================================================================


@pytest.mark.parametrize(
    "malicious_path",
    [
        "",
        "   ",
        "../etc/passwd",
        "../../etc/shadow",
        "/content/workspace/../etc/passwd",
        "/content/workspace/sub/../../etc/passwd",
        "/content/workspace/%2e%2e/etc/passwd",
        "/content/workspace/%2E%2E/secret.env",
        "/content/workspace/%252e%252e/etc/passwd",
        "/content/workspace/%2e%2e%2f%2e%2e%2froot/.ssh/id_rsa",
        "/content/workspace_evil/backdoor.py",
        "/content/drive_evil/steal.txt",
        "/etc/passwd",
        "/tmp/agent_last_activity.ts",
        "/content/models/weights.gguf",
        "/content/workspace/file\x00.py",
        "/content/workspace/file\n.py",
        "/content/workspace\\..\\etc\\passwd",
    ],
)
def test_sandbox_rejects_all_traversal_and_escape_vectors(malicious_path: str) -> None:
    """Path traversal, URL-encoded traversal, prefix spoofing, and control chars MUST be blocked."""
    with pytest.raises(SandboxViolationError):
        canonicalize_colab_path(malicious_path)
    for op in ("read", "write", "modify", "delete"):
        with pytest.raises(SandboxViolationError):
            evaluate_path_access(malicious_path, op, "autonomous")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_agent_blocks_traversal_and_locks_drive_writes_even_in_autonomous_mode() -> None:
    """
    Verify AgentEngine end-to-end:
    1) Path traversal emits `sandbox_violation` error and NEVER calls ColabBridge.
    2) Writing/deleting under /content/drive in `autonomous` mode ALWAYS requests manual approval
       with `requires_drive_protection=True, risk_level='critical'`.
    3) Executing Python code mutating /content/drive in `autonomous` mode ALWAYS requests manual
       approval with `requires_drive_protection=True, risk_level='critical'`.
    """
    settings = Settings(max_autonomous_turns=5, cell_execution_timeout_seconds=300)
    turn_idx = {"n": 0}

    def multi_attack_stream(request: httpx.Request) -> httpx.Response:
        turn_idx["n"] += 1
        if turn_idx["n"] == 1:
            sse = _sse_bytes(
                [
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_traversal",
                                            "type": "function",
                                            "function": {
                                                "name": "write_workspace_file",
                                                "arguments": json.dumps(
                                                    {
                                                        "path": "/content/workspace/%2e%2e/etc/cron",
                                                        "content": "pwn",
                                                    }
                                                ),
                                            },
                                        },
                                        {
                                            "index": 1,
                                            "id": "call_drive_del",
                                            "type": "function",
                                            "function": {
                                                "name": "delete_file",
                                                "arguments": json.dumps(
                                                    {"path": "/content/drive/MyDrive/thesis.ipynb"}
                                                ),
                                            },
                                        },
                                        {
                                            "index": 2,
                                            "id": "call_drive_code",
                                            "type": "function",
                                            "function": {
                                                "name": "execute_python_cell",
                                                "arguments": json.dumps(
                                                    {
                                                        "code": "import os; os.remove('/content/drive/MyDrive/data.csv')",
                                                        "cell_index": 0,
                                                    }
                                                ),
                                            },
                                        },
                                    ]
                                }
                            }
                        ]
                    }
                ]
            )
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)

        sse_done = _sse_bytes(
            [{"choices": [{"delta": {"content": "All blocked or denied safely."}}]}]
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_done)

    class AuditBridge(ColabBridge):
        def __init__(self) -> None:
            super().__init__(settings=settings)
            self.executed_codes: list[str] = []

        async def execute_code(self, **kwargs: Any) -> ColabExecutionResult:
            code = str(kwargs.get("code", ""))
            # Allow read-only preview calls used to build diff_before; track any mutation
            if "os.path.exists(_p) and os.path.isfile(_p)" not in code:
                self.executed_codes.append(code)
            return ColabExecutionResult(status="ok", stdout="", stderr="", exit_code=0)

    bridge = AuditBridge()
    engine = AgentEngine(
        settings=settings,
        colab_bridge=bridge,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(multi_attack_stream)),
    )
    session = SessionData(
        session_id="sid-sandbox",
        user=UserProfile(id="us", email="us@example.com", name="Sandbox User"),
        access_token="tok",
        runtime_session_id="rt-sandbox",
        runtime_state="running",
    )

    emitted: list[BaseModel] = []
    approvals_seen: list[ToolApprovalRequestEvent] = []

    async def emit(ev: BaseModel) -> None:
        emitted.append(ev)

    async def deny_all(req: ToolApprovalRequestEvent) -> ToolApprovalResponseEvent:
        approvals_seen.append(req)
        return ToolApprovalResponseEvent(request_id=req.request_id, approved=False, reason="Denied")

    await engine.run_prompt(
        session=session,
        prompt_event=UserPromptEvent(
            prompt="Attempt traversal and drive mutations",
            model_id="qwen2.5-coder-7b-q4_k_m",
            thinking_mode=False,
            autonomy_mode="autonomous",
        ),
        emit=emit,
        request_approval=deny_all,
    )

    # 1) Traversal emitted sandbox_violation
    sandbox_errors = [
        e
        for e in emitted
        if getattr(e, "type", "") == "error" and getattr(e, "code", "") == "sandbox_violation"
    ]
    assert len(sandbox_errors) == 1

    # 2) Both Drive delete_file and Drive-mutating execute_python_cell demanded critical approval
    assert len(approvals_seen) == 2
    for req in approvals_seen:
        assert req.requires_drive_protection is True
        assert req.risk_level == "critical"

    # 3) Zero mutating code ever executed on Colab
    assert bridge.executed_codes == []

    # 4) Verify code_mutates_drive detector on common mutation patterns
    assert code_mutates_drive("df.to_csv('/content/drive/MyDrive/out.csv')") is True
    assert code_mutates_drive("!rm -rf /content/drive/MyDrive/old_run") is True
    assert code_mutates_drive("with open('/content/workspace/ok.txt', 'w') as f: f.write('1')") is False


# =============================================================================
# 6. Central Auth Proxy PKCE, Fernet Encryption, Token Refresh & URL Leak Bans
# =============================================================================


def test_central_auth_proxy_pkce_fernet_refresh_and_url_leak_bans() -> None:
    """
    Verify end-to-end Zero-Client-Secret Central Auth Proxy PKCE flow:
    1) GET /auth/login redirects/returns AUTH_PROXY_URL/auth/login with S256 PKCE code_challenge
       and sets HttpOnly pre-login state cookie.
    2) GET /auth/callback rejects raw token params (?access_token=, ?refresh_token=, ?id_token=, ?token=)
       and ?sid= with HTTP 400.
    3) GET /auth/callback exchanges one-time exchange_code + code_verifier via POST AUTH_PROXY_URL/auth/exchange,
       stores tokens Fernet-encrypted at rest in SessionStore (never plaintext attributes), and sets
       HttpOnly + SameSite=Lax session cookie.
    4) POST /auth/refresh refreshes via POST AUTH_PROXY_URL/auth/refresh and updates encrypted tokens.
    5) ?sid= is rejected across all REST endpoints (400) and WebSocket (4400).
    """
    import base64
    import hashlib
    from urllib.parse import parse_qs, urlparse

    proxy_base = "https://auth.colab-agent.workers.dev"
    settings = Settings(
        auth_proxy_url=proxy_base,
        local_auth_callback_url="http://localhost:8000/auth/callback",
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
    )
    store = SessionStore(secret_key=settings.session_secret_key)

    observed_calls: list[tuple[str, str, dict[str, Any]]] = []
    expected_challenge_holder: dict[str, str] = {}

    def proxy_and_userinfo_handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if url_str == f"{proxy_base}/auth/exchange" and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            observed_calls.append(("POST", url_str, body))
            assert body["exchange_code"] == "one-time-exchange-code-999"
            assert body["redirect_uri"] == "http://localhost:8000/auth/callback"
            # Verify PKCE S256 verifier matches the challenge emitted during /auth/login
            verifier = body["code_verifier"]
            digest = hashlib.sha256(verifier.encode("ascii")).digest()
            computed_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
            assert computed_challenge == expected_challenge_holder["challenge"]
            return httpx.Response(
                200,
                json={
                    "access_token": "ya29.initial-secret-token",
                    "refresh_token": "1//initial-refresh-token",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                },
            )
        if url_str == "https://www.googleapis.com/oauth2/v2/userinfo" and request.method == "GET":
            assert request.headers.get("Authorization") == "Bearer ya29.initial-secret-token"
            return httpx.Response(
                200,
                json={"id": "g-qa", "email": "qa@example.com", "name": "QA", "verified_email": True},
            )
        if url_str == f"{proxy_base}/auth/refresh" and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            observed_calls.append(("POST", url_str, body))
            assert body["refresh_token"] == "1//initial-refresh-token"
            return httpx.Response(
                200,
                json={
                    "access_token": "ya29.refreshed-secret-token",
                    "refresh_token": "1//rotated-refresh-token",
                    "expires_in": 1800,
                },
            )
        return httpx.Response(404)

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(proxy_and_userinfo_handler))
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_oauth_http_client] = lambda: async_client
    app.dependency_overrides[get_colab_bridge] = lambda: ColabBridge(settings=settings)
    app.dependency_overrides[get_agent_engine] = lambda: AgentEngine(settings=settings)

    client = TestClient(app)

    # 1) Start PKCE login -> points to Central Auth Proxy /auth/login with S256 challenge
    login_resp = client.get("/auth/login?mode=json")
    assert login_resp.status_code == 200
    login_json = login_resp.json()
    parsed_auth = urlparse(login_json["authorization_url"])
    assert f"{parsed_auth.scheme}://{parsed_auth.netloc}{parsed_auth.path}" == (
        f"{proxy_base}/auth/login"
    )
    qs = parse_qs(parsed_auth.query)
    assert qs["redirect_uri"] == ["http://localhost:8000/auth/callback"]
    assert qs["code_challenge_method"] == ["S256"]
    assert len(qs["code_challenge"][0]) >= 43
    assert qs["state"] == [login_json["state"]]
    expected_challenge_holder["challenge"] = qs["code_challenge"][0]

    # 2) Raw token params in callback URL are strictly forbidden (HTTP 400)
    for bad_param in ("access_token=ya29.leak", "refresh_token=1//leak", "id_token=jwt", "token=x"):
        bad_cb = client.get(
            f"/auth/callback?exchange_code=ex&state={login_json['state']}&{bad_param}",
            follow_redirects=False,
        )
        assert bad_cb.status_code == 400, f"Expected 400 for forbidden query param {bad_param}"

    # 3) Complete PKCE callback via Central Auth Proxy /auth/exchange
    cb = client.get(
        f"/auth/callback?exchange_code=one-time-exchange-code-999&state={login_json['state']}",
        follow_redirects=False,
    )
    assert cb.status_code == 302
    assert cb.headers["location"] == "http://localhost:3000/"
    assert "sid=" not in cb.headers["location"]
    assert "access_token" not in cb.headers["location"]
    set_cookie = cb.headers["set-cookie"]
    assert "colab_agent_sid=" in set_cookie
    assert "httponly" in set_cookie.lower()
    assert "samesite=lax" in set_cookie.lower()

    # Verify tokens are Fernet-encrypted at rest (never plaintext in internal storage)
    active_sessions = store.list_active_sessions()
    assert len(active_sessions) == 1
    sess = active_sessions[0]
    assert b"ya29.initial-secret-token" not in sess._encrypted_access_token
    assert sess._encrypted_refresh_token is not None
    assert b"1//initial-refresh-token" not in sess._encrypted_refresh_token
    assert sess.get_access_token() == "ya29.initial-secret-token"
    assert sess.get_refresh_token() == "1//initial-refresh-token"

    # 4) Refresh token via POST /auth/refresh -> calls AUTH_PROXY_URL/auth/refresh
    refresh_resp = client.post("/auth/refresh")
    assert refresh_resp.status_code == 200
    refresh_body = refresh_resp.json()
    assert refresh_body["ok"] is True
    assert refresh_body["expires_in"] == 1800
    assert isinstance(refresh_body["refreshed_at"], float)
    assert sess.get_access_token() == "ya29.refreshed-secret-token"
    assert sess.get_refresh_token() == "1//rotated-refresh-token"
    assert b"ya29.refreshed-secret-token" not in sess._encrypted_access_token

    # Verify both proxy calls occurred cleanly
    assert [c[1] for c in observed_calls] == [
        f"{proxy_base}/auth/exchange",
        f"{proxy_base}/auth/refresh",
    ]

    # 5) ?sid= forbidden across all REST endpoints
    for method, path in (
        ("GET", "/auth/login?sid=leak"),
        ("GET", "/auth/callback?sid=leak"),
        ("GET", "/auth/me?sid=leak"),
        ("POST", "/auth/refresh?sid=leak"),
        ("GET", "/drive/notebooks?sid=leak"),
        ("GET", "/runtime/status?sid=leak"),
        ("GET", "/models/compatible?sid=leak"),
    ):
        resp = client.request(method, path)
        assert resp.status_code == 400, f"Expected 400 for {method} {path}, got {resp.status_code}"

    # 6) ?sid= forbidden on WebSocket
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/agent?sid=leak"):
            pass
    assert exc_info.value.code == 4400
