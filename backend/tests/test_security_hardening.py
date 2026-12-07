from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.config import Settings, get_settings
from app.main import create_app
from app.routers.auth import OAUTH_STATE_COOKIE_NAME, get_oauth_http_client
from app.routers.ws import get_agent_engine
from app.schemas.auth import UserProfile
from app.schemas.ws import ToolApprovalResponseEvent
from app.services.agent_engine import AgentEngine
from app.services.colab_bridge import (
    ColabBridge,
    get_colab_bridge,
    validate_mcp_endpoint,
    validate_notebook_id,
)
from app.services.sandbox import (
    DRIVE_ROOT,
    WORKSPACE_ROOT,
    assess_cell_code_risk,
    build_runtime_audit_wrapped_code,
    build_safe_remote_file_code,
    code_mutates_drive,
)
from app.services.session_store import SessionStore, get_session_store
from app.services.ws_manager import WebSocketManager, get_ws_manager


# -----------------------------------------------------------------------------
# [SEC-001] SSRF & Bearer Token Leak Protection for runtime_endpoint
# -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "malicious_endpoint",
    [
        "http://colaboratory.googleapis.com/mcp",
        "https://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1:8080/mcp",
        "https://[::1]/mcp",
        "https://localhost/mcp",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://attacker.local/mcp",
        "https://evil.example.com/mcp",
        "https://user:pass@colaboratory.googleapis.com/mcp",
        "https://colaboratory.googleapis.com@evil.example.com/mcp",
        "file:///etc/passwd",
    ],
)
def test_sec001_ssrf_runtime_endpoint_strictly_rejected(malicious_endpoint: str) -> None:
    with pytest.raises(ValueError):
        validate_mcp_endpoint(malicious_endpoint, "https://colaboratory.googleapis.com/mcp")

    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
        colab_mcp_url="https://colaboratory.googleapis.com/mcp",
    )
    store = SessionStore()
    session = store.create_session(
        user=UserProfile(id="sec-u1", email="sec1@example.com", name="Sec User"),
        access_token="ya29.sensitive-oauth-token",
    )

    outbound_requests: list[str] = []

    def fail_if_called(request: httpx.Request) -> httpx.Response:
        outbound_requests.append(str(request.url))
        return httpx.Response(500)

    bridge = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(fail_if_called)),
    )
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_colab_bridge] = lambda: bridge

    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    resp = client.post(
        "/runtime/start",
        json={"runtime_endpoint": malicious_endpoint},
    )
    assert resp.status_code == 400
    assert outbound_requests == []


def test_sec001_valid_official_endpoint_accepted() -> None:
    url = validate_mcp_endpoint(
        "https://colaboratory.googleapis.com/mcp",
        "https://colaboratory.googleapis.com/mcp",
    )
    assert url == "https://colaboratory.googleapis.com/mcp"


# -----------------------------------------------------------------------------
# [SEC-002] Remote File Tool Symlink / Realpath Sandbox Enforcement
# -----------------------------------------------------------------------------


def test_sec002_remote_file_code_enforces_realpath_and_blocks_escape(tmp_path: Path) -> None:
    for op in ("read", "write", "delete", "preview"):
        generated = build_safe_remote_file_code(
            operation=op,  # type: ignore[arg-type]
            canonical_path="/content/workspace/sample.txt",
            allowed_root=WORKSPACE_ROOT,
            content="safe" if op == "write" else None,
        )
        assert "os.path.realpath" in generated
        assert "os.path.islink" in generated
        assert "PermissionError" in generated

    # Execute generated write/read/delete/preview guards in a real Python subprocess
    # against a real temporary workspace and verify out-of-root realpath raises PermissionError.
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir()
    outside_file = tmp_path / "outside_secret.txt"
    outside_file.write_text("top-secret", encoding="utf-8")

    # Attempt reading outside_file while allowed_root is ws_dir
    escape_read_code = build_safe_remote_file_code(
        operation="read",
        canonical_path=str(outside_file),
        allowed_root=str(ws_dir),
    )
    proc = subprocess.run(
        [sys.executable, "-c", escape_read_code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "PermissionError" in proc.stderr

    # Attempt writing outside_file while allowed_root is ws_dir
    escape_write_code = build_safe_remote_file_code(
        operation="write",
        canonical_path=str(outside_file),
        allowed_root=str(ws_dir),
        content="overwritten",
    )
    proc_w = subprocess.run(
        [sys.executable, "-c", escape_write_code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_w.returncode != 0
    assert "PermissionError" in proc_w.stderr
    assert outside_file.read_text(encoding="utf-8") == "top-secret"


# -----------------------------------------------------------------------------
# [SEC-003] Two-Layer Defense for execute_python_cell (AST + sys.addaudithook)
# -----------------------------------------------------------------------------


def test_sec003_layer1_ast_catches_obfuscated_drive_and_privileged_calls() -> None:
    # Obfuscated string concatenation targeting /content/drive
    obfuscated_drive = "p = '/content/' + 'drive/MyDrive/secret.csv'\nopen(p, 'w').write('x')"
    assert code_mutates_drive(obfuscated_drive) is True
    risk_drive = assess_cell_code_risk(obfuscated_drive, "autonomous")
    assert risk_drive.requires_approval is True
    assert risk_drive.requires_drive_protection is True
    assert risk_drive.risk_level == "critical"

    # os.path.join targeting /content/drive
    join_drive = "import os\np = os.path.join('/content', 'drive', 'MyDrive', 'a.txt')\nos.remove(p)"
    assert code_mutates_drive(join_drive) is True
    risk_join = assess_cell_code_risk(join_drive, "autonomous")
    assert risk_join.requires_drive_protection is True
    assert risk_join.risk_level == "critical"

    # High-risk primitives in autonomous mode MUST require approval
    for risky_code in (
        "import os\nos.symlink('/content/drive', '/content/workspace/lnk')",
        "import subprocess\nsubprocess.run(['ls', '/content/drive'])",
        "import shutil\nshutil.rmtree('/content/workspace/tmp')",
        "import os\nos.system('rm -rf /tmp/x')",
        "from pathlib import Path\nPath('/etc/hosts').write_text('x')",
        "open('/tmp/agent_last_activity.ts', 'w').write('9999999999')",
        "open('/content/runtime_scripts/watchdog_daemon.py', 'w').write('x')",
        "!rm -rf /content/workspace/file",
    ):
        assessment = assess_cell_code_risk(risky_code, "autonomous")
        assert assessment.requires_approval is True, f"Expected approval for: {risky_code}"

    # Pure safe compute cell stays autonomous
    safe_assessment = assess_cell_code_risk("x = [i * 2 for i in range(10)]\nprint(sum(x))", "autonomous")
    assert safe_assessment.requires_approval is False


def test_sec003_layer2_runtime_audit_hook_blocks_escape_in_real_python(tmp_path: Path) -> None:
    outside_target = tmp_path / "escaped.txt"
    attack_code = f"open({str(outside_target)!r}, 'w').write('escaped!')"
    wrapped = build_runtime_audit_wrapped_code(attack_code, allow_drive_writes=False)
    assert "sys.addaudithook" in wrapped or "addaudithook" in wrapped

    proc = subprocess.run(
        [sys.executable, "-c", wrapped],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "PermissionError" in proc.stderr
    assert not outside_target.exists()

    # Subprocess execution also blocked by audit hook when unapproved
    subproc_code = "import subprocess\nsubprocess.Popen(['echo', 'hi'])"
    wrapped_sp = build_runtime_audit_wrapped_code(subproc_code, allow_drive_writes=False)
    proc_sp = subprocess.run(
        [sys.executable, "-c", wrapped_sp],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_sp.returncode != 0
    assert "PermissionError" in proc_sp.stderr

    # Drive root included only when allow_drive_writes=True
    wrapped_drive = build_runtime_audit_wrapped_code("print('ok')", allow_drive_writes=True)
    assert DRIVE_ROOT in wrapped_drive


# -----------------------------------------------------------------------------
# [SEC-004] Fail-Closed WATCHDOG_SHARED_SECRET & Random SESSION_SECRET_KEY
# -----------------------------------------------------------------------------


def test_sec004_watchdog_secret_fail_closed_and_session_secret_random() -> None:
    s1 = Settings(_env_file=None)
    s2 = Settings(_env_file=None)
    assert s1.watchdog_shared_secret == ""
    assert s1.session_secret_key != s2.session_secret_key
    assert "change-this" not in s1.session_secret_key.lower()

    for bad_secret in ("", "change-this-watchdog-shared-secret", "replace-with-watchdog-shared-secret"):
        settings = Settings(
            _env_file=None,
            frontend_origin="http://localhost:3000",
            allowed_origins="http://localhost:3000",
            watchdog_shared_secret=bad_secret,
        )
        app = create_app(settings=settings)
        app.dependency_overrides[get_settings] = lambda s=settings: s
        client = TestClient(app)

        resp = client.post(
            "/runtime/idle-signal",
            json={
                "event": "idle_warning_25m",
                "idle_seconds": 1500,
                "remaining_seconds": 300,
            },
            headers={"X-Watchdog-Secret": bad_secret or "anything"},
        )
        assert resp.status_code == 503


# -----------------------------------------------------------------------------
# [SEC-005] WebSocket Handshake Origin Validation (4403)
# -----------------------------------------------------------------------------


def test_sec005_websocket_rejects_disallowed_origin_with_4403() -> None:
    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000,tauri://localhost",
    )
    store = SessionStore()
    ws_manager = WebSocketManager()
    session = store.create_session(
        user=UserProfile(id="ws-u", email="ws@example.com", name="WS User"),
        access_token="tok",
    )

    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_ws_manager] = lambda: ws_manager
    app.dependency_overrides[get_colab_bridge] = lambda: ColabBridge(settings=settings)
    app.dependency_overrides[get_agent_engine] = lambda: AgentEngine(settings=settings)

    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    with pytest.raises(WebSocketDisconnect) as bad_origin_exc:
        with client.websocket_connect(
            "/ws/agent",
            headers={"Origin": "https://evil.attacker.com"},
        ):
            pass
    assert bad_origin_exc.value.code == 4403

    with client.websocket_connect(
        "/ws/agent",
        headers={"Origin": "http://localhost:3000"},
    ) as ws:
        ws.send_json({"type": "heartbeat", "source": "user"})
        msg = ws.receive_json()
        assert msg["type"] == "runtime_metrics"


# -----------------------------------------------------------------------------
# [SEC-006] Cross-Session ToolApproval Future Isolation
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sec006_tool_approval_futures_are_session_isolated() -> None:
    manager = WebSocketManager()
    future_a = manager.create_approval_future("session-A", "apr-shared-id")

    # Session B MUST NOT be able to approve or deny Session A's pending request
    hijack_attempt = ToolApprovalResponseEvent(
        request_id="apr-shared-id",
        approved=True,
        reason="Cross-session hijack attempt",
    )
    assert manager.resolve_approval("session-B", hijack_attempt) is False
    assert not future_a.done()

    # Legitimate owner Session A resolves cleanly
    owner_response = ToolApprovalResponseEvent(
        request_id="apr-shared-id",
        approved=False,
        reason="Denied by owner",
    )
    assert manager.resolve_approval("session-A", owner_response) is True
    result = await asyncio.wait_for(future_a, timeout=1.0)
    assert result.approved is False
    assert result.reason == "Denied by owner"


# -----------------------------------------------------------------------------
# [SEC-008] notebook_id Validation & OAuth Pre-Login State Cookie Binding
# -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_notebook_id",
    [
        "-leading-dash",
        "--cli-option-inject",
        "abc",
        "../traversal",
        "bad id with space",
        "id;rm -rf /",
    ],
)
def test_sec008_invalid_notebook_id_rejected(bad_notebook_id: str) -> None:
    with pytest.raises(ValueError):
        validate_notebook_id(bad_notebook_id)


def test_sec008_oauth_prelogin_state_cookie_blocks_login_csrf() -> None:
    settings = Settings(
        auth_proxy_url="https://auth.colab-agent.workers.dev",
        local_auth_callback_url="http://localhost:8000/auth/callback",
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
    )
    store = SessionStore(secret_key=settings.session_secret_key)

    def oauth_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://auth.colab-agent.workers.dev/auth/exchange":
            return httpx.Response(
                200,
                json={"access_token": "ya29.ok", "refresh_token": "1//ok", "expires_in": 3600},
            )
        if str(request.url) == "https://www.googleapis.com/oauth2/v2/userinfo":
            return httpx.Response(
                200,
                json={"id": "g-1", "email": "ok@example.com", "name": "OK", "verified_email": True},
            )
        return httpx.Response(404)

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(oauth_handler))
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_oauth_http_client] = lambda: async_client

    # Attacker obtains a valid server state via login
    attacker_client = TestClient(app)
    login_resp = attacker_client.get("/auth/login?mode=json")
    assert login_resp.status_code == 200
    state = login_resp.json()["state"]
    assert OAUTH_STATE_COOKIE_NAME in login_resp.headers.get("set-cookie", "")
    assert "httponly" in login_resp.headers.get("set-cookie", "").lower()

    # Victim browser lacks the pre-login state cookie -> Login CSRF blocked with 400
    victim_client = TestClient(app)
    csrf_resp = victim_client.get(
        f"/auth/callback?exchange_code=attacker-code&state={state}",
        follow_redirects=False,
    )
    assert csrf_resp.status_code == 400

    # Victim with mismatched cookie also blocked with 400
    victim_client.cookies.set(OAUTH_STATE_COOKIE_NAME, "wrong-cookie-state")
    mismatch_resp = victim_client.get(
        f"/auth/callback?exchange_code=attacker-code&state={state}",
        follow_redirects=False,
    )
    assert mismatch_resp.status_code == 400

    # Original browser with matching pre-login cookie succeeds and clears the pre-login cookie
    ok_resp = attacker_client.get(
        f"/auth/callback?exchange_code=legit-code&state={state}",
        follow_redirects=False,
    )
    assert ok_resp.status_code == 302
    assert "colab_agent_sid=" in ok_resp.headers.get("set-cookie", "")


def test_zero_client_secret_in_backend_app_code() -> None:
    app_root = Path(__file__).resolve().parents[1] / "app"
    for py_file in app_root.rglob("*.py"):
        content = py_file.read_text(encoding="utf-8")
        assert "GOOGLE_CLIENT_SECRET" not in content, f"Forbidden secret ref in {py_file}"
        assert "google_client_secret" not in content, f"Forbidden secret attr in {py_file}"


def test_sec009_layer1_ast_and_layer2_kernel_singleton_isolation() -> None:
    # Layer-1 AST catches importlib, os.open, os.truncate, os.mkdir, os.posix_spawn,
    # getattr/setattr/vars/globals, "".join(...), and f-string FormattedValue
    for obfuscated in (
        "import importlib\nimportlib.import_module('subprocess')",
        "import os\nos.open('/etc/passwd', os.O_WRONLY)",
        "import os\nos.truncate('/tmp/x', 0)",
        "import os\nos.mkdir('/tmp/evil')",
        "import os\nos.posix_spawn('/bin/sh', ['sh'], {})",
        "import os\ngetattr(os, 'sys' + 'tem')('id')",
        "import os\nvars(os)['system']('id')",
        "globals()['__builtins__']",
    ):
        assessment = assess_cell_code_risk(obfuscated, "autonomous")
        assert assessment.requires_approval is True, f"Expected approval for: {obfuscated}"

    join_drive = "p = ''.join(['/content/', 'drive/', 'MyDrive/secret.csv'])\nopen(p, 'w').write('x')"
    assert code_mutates_drive(join_drive) is True
    assert assess_cell_code_risk(join_drive, "autonomous").requires_drive_protection is True

    fstr_drive = "a = '/content'\nb = 'drive'\np = f'{a}/{b}/MyDrive/x.csv'\nopen(p, 'w').write('y')"
    assert code_mutates_drive(fstr_drive) is True
    assert assess_cell_code_risk(fstr_drive, "autonomous").requires_drive_protection is True

    # Layer-2: NO _SB_ACTIVE kill-switch, fresh namespace, single kernel-lifetime hook,
    # immutable sentinel, nested call blocked, ctypes blocked, allow_drive_writes != allow_process_exec
    cell1 = build_runtime_audit_wrapped_code(
        "assert '_SB_ACTIVE' not in globals()\n"
        "import sys\n"
        "try:\n"
        "    sys._colab_agent_sandbox_runner.tamper = 1\n"
        "    raise AssertionError('Sentinel mutation should fail')\n"
        "except PermissionError:\n"
        "    pass\n"
        "try:\n"
        "    sys._colab_agent_sandbox_runner('x = 1', ['/'], True)\n"
        "    raise AssertionError('Nested escalation should fail')\n"
        "except PermissionError:\n"
        "    pass\n"
        "print('CELL1_OK')\n",
        allow_drive_writes=True,
        allow_process_exec=False,
    )
    cell2 = build_runtime_audit_wrapped_code(
        "import ctypes\n"
        "ctypes.c_int(1)\n"
        "ctypes.addressof(ctypes.c_int(1))\n",
        allow_drive_writes=True,
        allow_process_exec=False,
    )
    # Count addaudithook calls across two wrapped cells in the same Python kernel
    harness = (
        "import sys\n"
        "_orig_add = sys.addaudithook\n"
        "_hook_count = [0]\n"
        "def _counting_add(h):\n"
        "    _hook_count[0] += 1\n"
        "    return _orig_add(h)\n"
        "sys.addaudithook = _counting_add\n"
        + cell1
        + "\n"
        + build_runtime_audit_wrapped_code("print('CELL1B_OK')", allow_drive_writes=False, allow_process_exec=False)
        + "\nprint(f'HOOKS={_hook_count[0]}')\n"
    )
    proc = subprocess.run([sys.executable, "-c", harness], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert "CELL1_OK" in proc.stdout
    assert "CELL1B_OK" in proc.stdout
    assert "HOOKS=1" in proc.stdout

    # ctypes.* blocked when allow_process_exec=False even if allow_drive_writes=True
    proc_ctypes = subprocess.run([sys.executable, "-c", cell2], capture_output=True, text=True, check=False)
    assert proc_ctypes.returncode != 0
    assert "PermissionError" in proc_ctypes.stderr


def test_sec010_host_csrf_and_security_headers_middleware() -> None:
    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
        watchdog_shared_secret="wd-secret-123",
    )
    store = SessionStore()
    session = store.create_session(
        user=UserProfile(id="h-1", email="h1@example.com", name="Host User"),
        access_token="tok",
    )
    app = create_app(settings=settings)
    app.dependency_overrides[get_session_store] = lambda: store

    client = TestClient(app)
    client.cookies.set("colab_agent_sid", session.session_id)

    # Security headers present on normal GET
    ok_resp = client.get("/health", headers={"Host": "localhost:8000"})
    assert ok_resp.status_code == 200
    assert ok_resp.headers["cache-control"] == "no-store"
    assert ok_resp.headers["pragma"] == "no-cache"
    assert ok_resp.headers["referrer-policy"] == "no-referrer"
    assert ok_resp.headers["x-content-type-options"] == "nosniff"
    assert ok_resp.headers["x-frame-options"] == "DENY"

    # IPv6 loopback host accepted
    ipv6_resp = client.get("/health", headers={"Host": "[::1]:8000"})
    assert ipv6_resp.status_code == 200

    # DNS rebinding Host rejected
    bad_host = client.get("/health", headers={"Host": "evil.attacker.com:8000"})
    assert bad_host.status_code == 400

    # CSRF Origin check rejects disallowed Origin on state-changing POST
    bad_origin = client.post("/runtime/stop", headers={"Origin": "https://evil.attacker.com"})
    assert bad_origin.status_code == 403

    # Sec-Fetch-Site: cross-site rejected unless Origin is explicitly allowlisted
    cross_site = client.post("/runtime/stop", headers={"Sec-Fetch-Site": "cross-site"})
    assert cross_site.status_code == 403

    # Allowed Origin succeeds
    good_origin = client.post("/runtime/stop", headers={"Origin": "http://localhost:3000"})
    assert good_origin.status_code == 200

    # /runtime/idle-signal is exempted from Origin/Sec-Fetch-Site check (uses X-Watchdog-Secret)
    idle_sig = client.post(
        "/runtime/idle-signal",
        json={"event": "idle_warning_25m", "idle_seconds": 1500, "remaining_seconds": 300},
        headers={"X-Watchdog-Secret": "wd-secret-123", "Origin": "https://colab.research.google.com"},
    )
    assert idle_sig.status_code == 200


@pytest.mark.asyncio
async def test_sec011_mcp_path_restriction_and_no_cli_fallback_on_401_or_secrets(monkeypatch) -> None:
    import app.services.colab_bridge as cb_mod

    cli_called = {"count": 0}

    async def fake_cli(*args, **kwargs):  # type: ignore[no-untyped-def]
        cli_called["count"] += 1
        raise AssertionError("CLI fallback must not be called on SSRF/401/secret payloads")

    with pytest.raises(ValueError):
        validate_mcp_endpoint(
            "https://colaboratory.googleapis.com/v1/admin",
            "https://colaboratory.googleapis.com/mcp",
        )

    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
    )

    def handler_401(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="Unauthorized")

    bridge = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler_401)),
    )
    monkeypatch.setattr(bridge, "_run_colab_cli", fake_cli)
    monkeypatch.setattr(cb_mod.shutil, "which", lambda _bin: "/usr/bin/colab")

    # 1) SSRF ValueError must not fall back to CLI
    with pytest.raises(ValueError):
        await bridge.execute_code(
            access_token="tok",
            runtime_session_id="rt-1",
            code="print(1)",
            runtime_endpoint="https://evil.example.com/mcp",
        )

    # 2) HTTP 401 must not fall back to CLI
    with pytest.raises(cb_mod.ColabBridgeError, match="401"):
        await bridge.execute_code(
            access_token="tok",
            runtime_session_id="rt-1",
            code="print(1)",
        )

    # 3) Secret-bearing run_script_with_env must not fall back to CLI even on 500
    def handler_500(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="Internal error")

    bridge_500 = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler_500)),
    )
    monkeypatch.setattr(bridge_500, "_run_colab_cli", fake_cli)
    with pytest.raises(cb_mod.ColabBridgeError, match="CLI fallback disabled"):
        await bridge_500.run_script_with_env(
            access_token="tok",
            runtime_session_id="rt-1",
            script_path="/content/runtime_scripts/drive_cache.py",
            args=["--mode", "restore"],
            env_vars={"GOOGLE_DRIVE_ACCESS_TOKEN": "ya29.secret"},
        )
    assert cli_called["count"] == 0
