from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

from app.config import Settings
from app.routers.auth import GOOGLE_USERINFO_URL
from app.services.colab_bridge import ACTIVITY_TIMESTAMP_PATH, NVIDIA_SMI_QUERY_CMD
from app.services.drive_service import (
    DRIVE_FILES_URL,
    NOTEBOOK_LIST_FIELDS,
    NOTEBOOK_LIST_QUERY,
)
from runtime_scripts import start_llama_server, watchdog_daemon

PROJECT_ROOT = Path(__file__).resolve().parent.parent

APP_CODE_DIRS = (
    PROJECT_ROOT / "apps" / "web" / "src",
    PROJECT_ROOT / "apps" / "auth-proxy" / "src",
    PROJECT_ROOT / "apps" / "auth-proxy" / "api",
    PROJECT_ROOT / "apps" / "desktop" / "src-tauri" / "src",
    PROJECT_ROOT / "backend" / "app",
    PROJECT_ROOT / "backend" / "runtime_scripts",
    PROJECT_ROOT / "backend" / "notebooks",
)

ZERO_CLIENT_SECRET_DIRS = (
    PROJECT_ROOT / "apps" / "web" / "src",
    PROJECT_ROOT / "apps" / "desktop" / "src-tauri" / "src",
    PROJECT_ROOT / "backend" / "app",
    PROJECT_ROOT / "backend" / "runtime_scripts",
    PROJECT_ROOT / "backend" / "notebooks",
)

PYTHON_CODE_DIRS = (
    PROJECT_ROOT / "backend" / "app",
    PROJECT_ROOT / "backend" / "runtime_scripts",
)

FORBIDDEN_MOCK_PATTERNS = re.compile(
    r"\b(simulated|simulated_output|mock|mock_data|dummy|fake_gpu|TODO|FIXME)\b",
    re.IGNORECASE,
)

FORBIDDEN_CLIENT_SECRET_PATTERN = re.compile(r"GOOGLE_CLIENT_SECRET", re.IGNORECASE)


def _iter_source_files(dirs: tuple[Path, ...] = APP_CODE_DIRS) -> list[Path]:
    files: list[Path] = []
    for base in dirs:
        if not base.exists():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            if "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            files.append(path)
    return files


def test_zero_mock_or_todo_markers_in_application_code() -> None:
    """Zero-tolerance scan across web, auth-proxy, desktop, backend, runtime_scripts, notebooks."""
    violations: list[str] = []
    for path in _iter_source_files(APP_CODE_DIRS):
        rel = path.relative_to(PROJECT_ROOT).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        for line_no, line in enumerate(text.splitlines(), start=1):
            match = FORBIDDEN_MOCK_PATTERNS.search(line)
            if match:
                violations.append(f"{rel}:{line_no}: matched {match.group(0)!r} -> {line.strip()}")

    assert violations == [], "Forbidden mock/TODO markers found:\n" + "\n".join(violations)


def test_zero_client_secret_in_local_backend_frontend_and_desktop() -> None:
    """
    Zero Client Secret invariant: GOOGLE_CLIENT_SECRET must NEVER exist in local backend,
    Next.js frontend, Tauri desktop app, runtime scripts, or local .env.example definitions.
    """
    violations: list[str] = []
    for path in _iter_source_files(ZERO_CLIENT_SECRET_DIRS):
        rel = path.relative_to(PROJECT_ROOT).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        for line_no, line in enumerate(text.splitlines(), start=1):
            if FORBIDDEN_CLIENT_SECRET_PATTERN.search(line):
                violations.append(f"{rel}:{line_no}: {line.strip()}")

    tauri_conf = PROJECT_ROOT / "apps" / "desktop" / "src-tauri" / "tauri.conf.json"
    if tauri_conf.is_file():
        conf_text = tauri_conf.read_text(encoding="utf-8")
        if FORBIDDEN_CLIENT_SECRET_PATTERN.search(conf_text):
            violations.append("apps/desktop/src-tauri/tauri.conf.json contains GOOGLE_CLIENT_SECRET")

    assert violations == [], (
        "GOOGLE_CLIENT_SECRET must ONLY live inside Central Auth Proxy (apps/auth-proxy):\n"
        + "\n".join(violations)
    )

    # Backend Settings must expose AUTH_PROXY_URL and must NOT expose google_client_secret
    assert "google_client_secret" not in Settings.model_fields
    assert "google_client_id" not in Settings.model_fields
    assert "auth_proxy_url" in Settings.model_fields
    assert "local_auth_callback_url" in Settings.model_fields

    # Active env assignments in root & backend .env.example must never define GOOGLE_CLIENT_SECRET=
    for env_example in (PROJECT_ROOT / ".env.example", PROJECT_ROOT / "backend" / ".env.example"):
        assert env_example.is_file(), f"Missing {env_example}"
        for line_no, raw_line in enumerate(env_example.read_text(encoding="utf-8").splitlines(), 1):
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            key = stripped.split("=", 1)[0].strip().upper()
            assert key != "GOOGLE_CLIENT_SECRET", (
                f"{env_example.relative_to(PROJECT_ROOT)}:{line_no} defines GOOGLE_CLIENT_SECRET"
            )

    # Root .gitignore must protect all secret files
    gitignore_text = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    for pattern in (".env", ".env.*", ".dev.vars", "*.pem", "*.key"):
        assert pattern in gitignore_text, f".gitignore missing secret exclusion: {pattern}"


def test_zero_empty_pass_ellipsis_or_not_implemented_in_python_app() -> None:
    """Zero-tolerance AST scan: no empty pass bodies, ellipsis stubs, or NotImplementedError."""
    violations: list[str] = []
    for base in PYTHON_CODE_DIRS:
        for path in sorted(base.rglob("*.py")):
            rel = path.relative_to(PROJECT_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    body = list(node.body)
                    if (
                        body
                        and isinstance(body[0], ast.Expr)
                        and isinstance(body[0].value, ast.Constant)
                        and isinstance(body[0].value.value, str)
                    ):
                        body = body[1:]

                    is_exception_subclass = isinstance(node, ast.ClassDef) and any(
                        isinstance(b, ast.Name)
                        and b.id in ("Exception", "ValueError", "RuntimeError")
                        for b in node.bases
                    )
                    if not body and not is_exception_subclass:
                        violations.append(f"{rel}:{node.lineno}: empty body in {node.name}")
                    elif len(body) == 1:
                        stmt = body[0]
                        if isinstance(stmt, ast.Pass):
                            violations.append(f"{rel}:{stmt.lineno}: pass-only body in {node.name}")
                        elif (
                            isinstance(stmt, ast.Expr)
                            and isinstance(stmt.value, ast.Constant)
                            and stmt.value.value is Ellipsis
                        ):
                            violations.append(
                                f"{rel}:{stmt.lineno}: ellipsis-only body in {node.name}"
                            )

                if isinstance(node, ast.Raise) and node.exc is not None:
                    exc_name = None
                    if isinstance(node.exc, ast.Call) and isinstance(node.exc.func, ast.Name):
                        exc_name = node.exc.func.id
                    elif isinstance(node.exc, ast.Name):
                        exc_name = node.exc.id
                    if exc_name == "NotImplementedError":
                        violations.append(f"{rel}:{node.lineno}: raises NotImplementedError")

    assert violations == [], "Empty/stub Python implementations found:\n" + "\n".join(violations)


def test_api_references_central_auth_proxy_and_google_oauth_5_scopes() -> None:
    """Verify Central Auth Proxy endpoints, Google OAuth URLs, 5 scopes, and 60s PKCE exchange."""
    assert GOOGLE_USERINFO_URL == "https://www.googleapis.com/oauth2/v2/userinfo"

    proxy_index = (PROJECT_ROOT / "apps" / "auth-proxy" / "src" / "index.ts").read_text(
        encoding="utf-8"
    )
    proxy_redirect = (PROJECT_ROOT / "apps" / "auth-proxy" / "src" / "redirect.ts").read_text(
        encoding="utf-8"
    )
    proxy_store = (PROJECT_ROOT / "apps" / "auth-proxy" / "src" / "store.ts").read_text(
        encoding="utf-8"
    )

    assert '"https://accounts.google.com/o/oauth2/v2/auth"' in proxy_index
    assert '"https://oauth2.googleapis.com/token"' in proxy_index

    expected_scopes = (
        "openid",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
        "https://www.googleapis.com/auth/drive.file",
        "https://www.googleapis.com/auth/drive.readonly",
    )
    for scope in expected_scopes:
        assert f'"{scope}"' in proxy_index, f"Missing mandatory scope in auth-proxy: {scope}"

    for proxy_route in ("/auth/login", "/auth/google/callback", "/auth/exchange", "/auth/refresh"):
        assert f'"{proxy_route}"' in proxy_index, f"Auth proxy missing route: {proxy_route}"

    for allowed_cb in (
        "http://localhost:8000/auth/callback",
        "http://127.0.0.1:8000/auth/callback",
        "colabagent://auth/callback",
    ):
        assert f'"{allowed_cb}"' in proxy_redirect, f"Missing allowlisted callback: {allowed_cb}"

    assert "EXCHANGE_CODE_TTL_SECONDS = 60" in proxy_store

    # Local backend auth router must talk to Central Auth Proxy (never Google token endpoint directly)
    backend_auth_src = (PROJECT_ROOT / "backend" / "app" / "routers" / "auth.py").read_text(
        encoding="utf-8"
    )
    assert "https://oauth2.googleapis.com/token" not in backend_auth_src
    assert "/auth/exchange" in backend_auth_src
    assert "/auth/refresh" in backend_auth_src


def test_api_references_drive_v3_endpoints_query_and_fields() -> None:
    """Verify Google Drive API v3 list/read endpoints, q filter, and fields."""
    assert DRIVE_FILES_URL == "https://www.googleapis.com/drive/v3/files"
    assert (
        "mimeType = 'application/vnd.google.colaboratory' or name contains '.ipynb'"
        in NOTEBOOK_LIST_QUERY
    )
    assert NOTEBOOK_LIST_FIELDS == "files(id, name, modifiedTime, mimeType)"

    drive_src = (PROJECT_ROOT / "backend" / "app" / "services" / "drive_service.py").read_text(
        encoding="utf-8"
    )
    assert '"alt": "media"' in drive_src
    # Drive token refresh must also go exclusively through Central Auth Proxy
    assert "https://oauth2.googleapis.com/token" not in drive_src
    assert "/auth/refresh" in drive_src


def test_api_references_colab_mcp_and_nvidia_smi_command() -> None:
    """Verify official Colab MCP endpoint and exact nvidia-smi query in bridge and runtime scripts."""
    cfg = Settings()
    assert cfg.colab_mcp_url == "https://colaboratory.googleapis.com/mcp"

    expected_cmd = (
        "nvidia-smi --query-gpu=name,memory.total,memory.free --format=csv,noheader,nounits"
    )
    assert NVIDIA_SMI_QUERY_CMD == expected_cmd
    assert " ".join(start_llama_server.NVIDIA_SMI_CMD) == expected_cmd


def test_api_references_llama_server_flags_and_endpoints() -> None:
    """Verify exact llama-server CLI flags and /health + /v1/chat/completions endpoints."""
    cmd = start_llama_server.build_llama_server_command(
        llama_bin="llama-server",
        model_path="/content/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf",
        dynamic_ctx=16384,
    )
    assert cmd == [
        "llama-server",
        "-m",
        "/content/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf",
        "--host",
        "127.0.0.1",
        "--port",
        "8080",
        "-ngl",
        "99",
        "-ctk",
        "q8_0",
        "-ctv",
        "q8_0",
        "--flash-attn",
        "-c",
        "16384",
    ]
    assert start_llama_server.DEFAULT_HOST == "127.0.0.1"
    assert start_llama_server.DEFAULT_PORT == 8080
    assert start_llama_server.DEFAULT_NGL == 99

    agent_src = (PROJECT_ROOT / "backend" / "app" / "services" / "agent_engine.py").read_text(
        encoding="utf-8"
    )
    assert "/v1/chat/completions" in agent_src
    assert '"stream": True' in agent_src

    bridge_src = (PROJECT_ROOT / "backend" / "app" / "services" / "colab_bridge.py").read_text(
        encoding="utf-8"
    )
    assert "/health" in bridge_src


def test_api_references_watchdog_thresholds_and_no_threading() -> None:
    """Verify watchdog constants, runtime.unassign(), and strict ban on Python threading."""
    assert ACTIVITY_TIMESTAMP_PATH == "/tmp/agent_last_activity.ts"
    assert watchdog_daemon.DEFAULT_ACTIVITY_FILE == "/tmp/agent_last_activity.ts"
    assert watchdog_daemon.POLL_INTERVAL_SECONDS == 15
    assert watchdog_daemon.WARNING_THRESHOLD_SECONDS == 1500
    assert watchdog_daemon.SHUTDOWN_THRESHOLD_SECONDS == 1800

    wd_path = PROJECT_ROOT / "backend" / "runtime_scripts" / "watchdog_daemon.py"
    wd_src = wd_path.read_text(encoding="utf-8")
    tree = ast.parse(wd_src, filename=str(wd_path))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("threading"), "threading import forbidden in watchdog"
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("threading"), "threading import forbidden in watchdog"
            for alias in node.names:
                assert alias.name != "ThreadPoolExecutor", "ThreadPoolExecutor forbidden in watchdog"

    assert "from google.colab import runtime" in wd_src
    assert "runtime.unassign()" in wd_src
    assert "idle_warning_25m" in wd_src
    assert "runtime_auto_closed" in wd_src


def test_bootstrap_notebook_is_valid_ipynb_and_uses_real_scripts() -> None:
    """Verify backend/notebooks/colab_agent_bootstrap.ipynb is valid nbformat 4 JSON."""
    nb_path = PROJECT_ROOT / "backend" / "notebooks" / "colab_agent_bootstrap.ipynb"
    data = json.loads(nb_path.read_text(encoding="utf-8"))
    assert data["nbformat"] == 4
    assert len(data["cells"]) >= 5

    all_code = "\n".join(
        "".join(cell.get("source", []))
        for cell in data["cells"]
        if cell.get("cell_type") == "code"
    )
    assert "/content/workspace" in all_code
    assert "/content/models" in all_code
    assert "/tmp/agent_last_activity.ts" in all_code
    assert "nvidia-smi" in all_code
    assert "watchdog_daemon.py" in all_code
    assert "download_model.py" in all_code
    assert "start_llama_server.py" in all_code
    assert "http://127.0.0.1:8080/health" in all_code


def test_cors_forbids_wildcard_in_settings() -> None:
    """Verify wildcard '*' is strictly rejected in CORS settings."""
    with pytest.raises(ValueError):
        Settings(allowed_origins="*")
    with pytest.raises(ValueError):
        Settings(allowed_origins="http://localhost:3000,*")
    with pytest.raises(ValueError):
        Settings(frontend_origin="*")
