#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
BACKEND_DIR="$ROOT_DIR/backend"
WEB_DIR="$ROOT_DIR/apps/web"
LOG_DIR="$ROOT_DIR/.logs"
ROOT_ENV="$ROOT_DIR/.env"
ROOT_ENV_EXAMPLE="$ROOT_DIR/.env.example"
BACKEND_ENV="$BACKEND_DIR/.env"
BACKEND_ENV_EXAMPLE="$BACKEND_DIR/.env.example"

mkdir -p "$LOG_DIR"

# Include common Homebrew / user tool locations for macOS double-click launches
for extra_bin in "/opt/homebrew/bin" "/usr/local/bin" "$HOME/.local/bin"; do
    if [ -d "$extra_bin" ]; then
        case ":$PATH:" in
            *":$extra_bin:"*) ;;
            *) PATH="$extra_bin:$PATH" ;;
        esac
    fi
done
export PATH

STARTED_BACKEND_PID=""
STARTED_FRONTEND_PID=""

cleanup() {
    if [ -n "$STARTED_FRONTEND_PID" ] && kill -0 "$STARTED_FRONTEND_PID" 2>/dev/null; then
        kill "$STARTED_FRONTEND_PID" 2>/dev/null || true
    fi
    if [ -n "$STARTED_BACKEND_PID" ] && kill -0 "$STARTED_BACKEND_PID" 2>/dev/null; then
        kill "$STARTED_BACKEND_PID" 2>/dev/null || true
    fi
}
trap cleanup EXIT INT TERM

if ! command -v python3 >/dev/null 2>&1; then
    echo "[ColabForge] ERROR: python3 (3.11+) is required but was not found in PATH." >&2
    exit 1
fi
if ! python3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" 2>/dev/null; then
    echo "[ColabForge] ERROR: Python 3.11 or newer is required." >&2
    exit 1
fi
if ! command -v npm >/dev/null 2>&1; then
    echo "[ColabForge] ERROR: Node.js / npm (Node 22 LTS recommended) is required but was not found in PATH." >&2
    exit 1
fi

# 1. Initialize and migrate backend/.env
python3 - "$ROOT_ENV" "$ROOT_ENV_EXAMPLE" "$BACKEND_ENV" "$BACKEND_ENV_EXAMPLE" <<'PYEOF'
import os
import re
import secrets
import shutil
import sys

root_env, root_example, backend_env, backend_example = sys.argv[1:5]
default_proxy = "https://auth-proxy-steel.vercel.app"

def render_template(tpl_path, out_path):
    with open(tpl_path, "r", encoding="utf-8") as f:
        text = f.read()
    session_secret = secrets.token_urlsafe(36)
    watchdog_secret = secrets.token_urlsafe(36)
    text = re.sub(r"(?m)^SESSION_SECRET_KEY=replace-with-.*$", f"SESSION_SECRET_KEY={session_secret}", text)
    text = re.sub(r"(?m)^WATCHDOG_SHARED_SECRET=replace-with-.*$", f"WATCHDOG_SHARED_SECRET={watchdog_secret}", text)
    text = re.sub(r"(?m)^AUTH_PROXY_URL=https://auth\.colab-agent\.workers\.dev/?\s*$", f"AUTH_PROXY_URL={default_proxy}\n", text)
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)

if not os.path.exists(backend_env):
    if os.path.exists(root_env):
        shutil.copyfile(root_env, backend_env)
    elif os.path.exists(backend_example):
        render_template(backend_example, backend_env)
    elif os.path.exists(root_example):
        render_template(root_example, backend_env)

if os.path.exists(backend_env):
    with open(backend_env, "r", encoding="utf-8") as f:
        raw = f.read()
    migrated = re.sub(r"(?m)^AUTH_PROXY_URL=https://auth\.colab-agent\.workers\.dev/?\s*$", f"AUTH_PROXY_URL={default_proxy}\n", raw)
    if migrated != raw:
        with open(backend_env, "w", encoding="utf-8", newline="\n") as f:
            f.write(migrated)
PYEOF

load_dotenv() {
    local env_file="$1"
    [ -f "$env_file" ] || return 0
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        case "$line" in
            ""|\#*) continue ;;
        esac
        case "$line" in
            *=*)
                local key="${line%%=*}"
                local val="${line#*=}"
                key="$(printf '%s' "$key" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
                val="$(printf '%s' "$val" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
                case "$val" in
                    \"*\") val="${val#\"}"; val="${val%\"}" ;;
                    \'*\') val="${val#\'}"; val="${val%\'}" ;;
                esac
                if [ -n "$key" ] && [ -z "${!key:-}" ]; then
                    export "$key=$val"
                fi
                ;;
        esac
    done < "$env_file"
}

load_dotenv "$BACKEND_ENV"
load_dotenv "$ROOT_ENV"

if [ -z "${AUTH_PROXY_URL:-}" ] || [ "$AUTH_PROXY_URL" = "https://auth.colab-agent.workers.dev" ]; then
    export AUTH_PROXY_URL="https://auth-proxy-steel.vercel.app"
fi

port_in_use() {
    local port="$1"
    python3 - "$port" <<'PYEOF'
import socket, sys
port = int(sys.argv[1])
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
try:
    s.bind(("127.0.0.1", port))
    sys.exit(1)
except OSError:
    sys.exit(0)
finally:
    s.close()
PYEOF
}

backend_healthy() {
    local port="$1"
    python3 - "$port" <<'PYEOF'
import json, sys, urllib.request
port = int(sys.argv[1])
try:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        sys.exit(0 if data.get("status") == "ok" else 1)
except Exception:
    sys.exit(1)
PYEOF
}

frontend_healthy() {
    local port="$1"
    python3 - "$port" <<'PYEOF'
import sys, urllib.request
port = int(sys.argv[1])
try:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/login", timeout=2) as resp:
        body = resp.read().decode("utf-8", errors="ignore")
        sys.exit(0 if resp.status == 200 and ("ColabForge" in body or "Colab Agent" in body) else 1)
except Exception:
    sys.exit(1)
PYEOF
}

BACKEND_PORT=8000
WEB_PORT=""

for p in 3000 3001 3002 3003 3004 3005 3006 3007 3008 3009 3010; do
    if frontend_healthy "$p"; then
        WEB_PORT="$p"
        break
    fi
done

BACKEND_HEALTHY=0
if backend_healthy "$BACKEND_PORT"; then
    BACKEND_HEALTHY=1
elif port_in_use "$BACKEND_PORT"; then
    CONFLICT_INFO="unknown process"
    if command -v lsof >/dev/null 2>&1; then
        LSOF_LINE="$(lsof -nP -iTCP:"$BACKEND_PORT" -sTCP:LISTEN 2>/dev/null | awk 'NR==2 {print $1 " (PID " $2 ")"}')"
        if [ -n "$LSOF_LINE" ]; then
            CONFLICT_INFO="$LSOF_LINE"
        fi
    fi
    echo "[ColabForge] ERROR: Port $BACKEND_PORT is already in use by $CONFLICT_INFO. Close it and relaunch ColabForge." >&2
    exit 1
fi

FRONTEND_HEALTHY=0
if [ -n "$WEB_PORT" ]; then
    FRONTEND_HEALTHY=1
fi

# 2. Prepare Python .venv and Node dependencies if either service needs launching
VENV_DIR="$BACKEND_DIR/.venv"
VENV_PYTHON="$VENV_DIR/bin/python"

if [ "$BACKEND_HEALTHY" -eq 0 ] || [ "$FRONTEND_HEALTHY" -eq 0 ]; then
    if [ ! -x "$VENV_PYTHON" ]; then
        echo "[ColabForge] Creating Python virtual environment at backend/.venv..."
        python3 -m venv "$VENV_DIR"
    fi

    REQ_FILE="$BACKEND_DIR/requirements-runtime.txt"
    if [ ! -f "$REQ_FILE" ]; then
        REQ_FILE="$BACKEND_DIR/requirements.txt"
    fi

    if ! "$VENV_PYTHON" -c "import fastapi, uvicorn, cryptography, httpx, pydantic_settings" 2>/dev/null; then
        echo "[ColabForge] Installing Python backend packages..."
        "$VENV_PYTHON" -m pip install --disable-pip-version-check --prefer-binary --quiet -r "$REQ_FILE"
    fi

    NEXT_BIN="$WEB_DIR/node_modules/.bin/next"
    if [ ! -x "$NEXT_BIN" ]; then
        echo "[ColabForge] Installing Node.js UI packages..."
        (cd "$WEB_DIR" && npm install --no-audit --no-fund)
    fi
fi

if [ -z "$WEB_PORT" ]; then
    for p in 3000 3001 3002 3003 3004 3005 3006 3007 3008 3009 3010; do
        if ! port_in_use "$p"; then
            WEB_PORT="$p"
            break
        fi
    done
    if [ -z "$WEB_PORT" ]; then
        echo "[ColabForge] ERROR: No free port found between 3000 and 3010." >&2
        exit 1
    fi
fi

export NEXT_PUBLIC_API_URL="http://127.0.0.1:$BACKEND_PORT"
export NEXT_PUBLIC_WS_URL="ws://127.0.0.1:$BACKEND_PORT/ws/agent"
export LOCAL_AUTH_CALLBACK_URL="http://127.0.0.1:$BACKEND_PORT/auth/callback"
export FRONTEND_ORIGIN="http://127.0.0.1:$WEB_PORT"
export ALLOWED_ORIGINS="$(python3 - "$WEB_PORT" "${ALLOWED_ORIGINS:-}" <<'PYEOF'
import sys
web_port = sys.argv[1]
existing = sys.argv[2]
required = [
    f"http://127.0.0.1:{web_port}",
    f"http://localhost:{web_port}",
    "tauri://localhost",
    "http://tauri.localhost",
]
items = []
for part in existing.split(","):
    p = part.strip()
    if p and p not in items:
        items.append(p)
for req in required:
    if req not in items:
        items.append(req)
print(",".join(items))
PYEOF
)"

# 3. Start FastAPI backend if not already healthy
if [ "$BACKEND_HEALTHY" -eq 0 ]; then
    (
        cd "$BACKEND_DIR"
        exec "$VENV_PYTHON" -m uvicorn app.main:app --host 127.0.0.1 --port "$BACKEND_PORT"
    ) >"$LOG_DIR/backend.log" 2>"$LOG_DIR/backend.err.log" &
    STARTED_BACKEND_PID="$!"

    BACKEND_READY=0
    i=0
    while [ "$i" -lt 40 ]; do
        if ! kill -0 "$STARTED_BACKEND_PID" 2>/dev/null; then
            echo "[ColabForge] ERROR: Backend failed to start. See .logs/backend.err.log." >&2
            exit 1
        fi
        if backend_healthy "$BACKEND_PORT"; then
            BACKEND_READY=1
            break
        fi
        sleep 0.5
        i=$((i + 1))
    done
    if [ "$BACKEND_READY" -eq 0 ]; then
        echo "[ColabForge] ERROR: Timed out waiting for backend health check." >&2
        exit 1
    fi
fi

# 4. Start Next.js frontend if not already serving ColabForge
if [ "$FRONTEND_HEALTHY" -eq 0 ]; then
    (
        cd "$WEB_DIR"
        exec "$WEB_DIR/node_modules/.bin/next" dev --hostname 127.0.0.1 --port "$WEB_PORT"
    ) >"$LOG_DIR/frontend.log" 2>"$LOG_DIR/frontend.err.log" &
    STARTED_FRONTEND_PID="$!"

    WEB_READY=0
    i=0
    while [ "$i" -lt 240 ]; do
        if ! kill -0 "$STARTED_FRONTEND_PID" 2>/dev/null; then
            echo "[ColabForge] ERROR: ColabForge UI failed to start. See .logs/frontend.err.log." >&2
            exit 1
        fi
        if frontend_healthy "$WEB_PORT"; then
            WEB_READY=1
            break
        fi
        sleep 0.5
        i=$((i + 1))
    done
    if [ "$WEB_READY" -eq 0 ]; then
        echo "[ColabForge] ERROR: Timed out waiting for ColabForge UI on port $WEB_PORT." >&2
        exit 1
    fi
fi

# 5. Open dedicated frameless app window or fall back to open/xdg-open
APP_URL="http://127.0.0.1:$WEB_PORT"
PROFILE_DIR="$HOME/.colabforge/app-profile"

find_browser_exe() {
    for mac_bin in \
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
        "$HOME/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
        "/Applications/Chromium.app/Contents/MacOS/Chromium" \
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge" \
        "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"; do
        if [ -x "$mac_bin" ]; then
            printf '%s\n' "$mac_bin"
            return 0
        fi
    done
    for linux_bin in google-chrome google-chrome-stable chromium chromium-browser microsoft-edge brave-browser; do
        if command -v "$linux_bin" >/dev/null 2>&1; then
            command -v "$linux_bin"
            return 0
        fi
    done
    return 1
}

BROWSER_EXE=""
if BROWSER_EXE="$(find_browser_exe)"; then
    mkdir -p "$PROFILE_DIR"
    "$BROWSER_EXE" \
        --app="$APP_URL" \
        --user-data-dir="$PROFILE_DIR" \
        --window-size=1440,920 \
        --no-first-run \
        --no-default-browser-check &
    APP_PID="$!"

    i=0
    while [ "$i" -lt 16 ]; do
        if command -v pgrep >/dev/null 2>&1 && pgrep -f "$PROFILE_DIR" >/dev/null 2>&1; then
            break
        fi
        sleep 0.5
        i=$((i + 1))
    done

    while kill -0 "$APP_PID" 2>/dev/null || { command -v pgrep >/dev/null 2>&1 && pgrep -f "$PROFILE_DIR" >/dev/null 2>&1; }; do
        sleep 2
    done
else
    if command -v open >/dev/null 2>&1; then
        open "$APP_URL"
    elif command -v xdg-open >/dev/null 2>&1; then
        xdg-open "$APP_URL" >/dev/null 2>&1 &
    else
        echo "[ColabForge] Open $APP_URL in your browser."
    fi
    echo "[ColabForge] Running at $APP_URL (press Ctrl+C to stop)."
    while true; do
        if [ -n "$STARTED_BACKEND_PID" ] && ! kill -0 "$STARTED_BACKEND_PID" 2>/dev/null; then
            break
        fi
        if [ -n "$STARTED_FRONTEND_PID" ] && ! kill -0 "$STARTED_FRONTEND_PID" 2>/dev/null; then
            break
        fi
        sleep 2
    done
fi
