#!/usr/bin/env bash
set -euo pipefail

SOURCE="${BASH_SOURCE[0]:-$0}"
while [ -L "$SOURCE" ]; do
    DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
    TARGET="$(readlink "$SOURCE")"
    case "$TARGET" in
        /*) SOURCE="$TARGET" ;;
        *) SOURCE="$DIR/$TARGET" ;;
    esac
done
ROOT_DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"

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

kill_pid_and_children() {
    local pid="$1"
    [ -n "$pid" ] || return 0
    local child=""
    local children=""
    if command -v pgrep >/dev/null 2>&1; then
        children="$(pgrep -P "$pid" 2>/dev/null || true)"
    elif command -v ps >/dev/null 2>&1; then
        children="$(ps -eo pid=,ppid= 2>/dev/null | awk -v p="$pid" '$2 == p { print $1 }' || true)"
    fi
    for child in $children; do
        kill_pid_and_children "$child"
    done
    if kill -0 "$pid" 2>/dev/null; then
        kill "$pid" 2>/dev/null || true
    fi
}

cleanup() {
    trap - EXIT INT TERM
    kill_pid_and_children "$STARTED_FRONTEND_PID"
    kill_pid_and_children "$STARTED_BACKEND_PID"
    wait 2>/dev/null || true
}
trap cleanup EXIT INT TERM

find_python_bin() {
    local cand=""
    for cand in python3.12 python3.11 python3.13 python3; do
        if command -v "$cand" >/dev/null 2>&1; then
            if "$cand" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >/dev/null 2>&1; then
                command -v "$cand"
                return 0
            fi
        fi
    done
    return 1
}

PYTHON_BIN="$(find_python_bin || true)"
if [ -z "$PYTHON_BIN" ]; then
    echo "[ColabForge] ERROR: Python 3.11 or newer (python3.12/python3.11/python3.13/python3) is required." >&2
    exit 1
fi

check_node_version() {
    if ! command -v node >/dev/null 2>&1 || ! command -v npm >/dev/null 2>&1; then
        return 1
    fi
    local ver_raw=""
    ver_raw="$(node -v 2>/dev/null || true)"
    "$PYTHON_BIN" - "$ver_raw" <<'PYEOF'
import re, sys
raw = sys.argv[1].strip()
m = re.match(r"^v(\d+)\.(\d+)\.(\d+)", raw)
if not m:
    sys.exit(1)
major, minor = int(m.group(1)), int(m.group(2))
sys.exit(0 if (major > 18 or (major == 18 and minor >= 18)) else 1)
PYEOF
}

if ! check_node_version; then
    echo "[ColabForge] ERROR: Node.js 18.18+ and npm (Node 22 LTS recommended) are required." >&2
    exit 1
fi

# 1. Initialize and migrate backend/.env (and root .env if present)
"$PYTHON_BIN" - "$ROOT_ENV" "$ROOT_ENV_EXAMPLE" "$BACKEND_ENV" "$BACKEND_ENV_EXAMPLE" <<'PYEOF'
import os
import re
import secrets
import shutil
import sys

os.umask(0o077)

root_env, root_example, backend_env, backend_example = sys.argv[1:5]
default_proxy = "https://auth-proxy-steel.vercel.app"
session_secret = secrets.token_urlsafe(36)
watchdog_secret = secrets.token_urlsafe(36)

def update_text(text):
    text = re.sub(
        r'(?m)^SESSION_SECRET_KEY=(?:["\']?)replace-with-[^\r\n]*(\r?)$',
        f"SESSION_SECRET_KEY={session_secret}\\1",
        text,
    )
    text = re.sub(
        r'(?m)^WATCHDOG_SHARED_SECRET=(?:["\']?)replace-with-[^\r\n]*(\r?)$',
        f"WATCHDOG_SHARED_SECRET={watchdog_secret}\\1",
        text,
    )
    text = re.sub(
        r'(?m)^AUTH_PROXY_URL=(?:["\']?)https://auth\.colab-agent\.workers\.dev/?(?:["\']?)[ \t]*(\r?)$',
        f"AUTH_PROXY_URL={default_proxy}\\1",
        text,
    )
    return text

def render_template(tpl_path, out_path):
    with open(tpl_path, "r", encoding="utf-8") as f:
        text = f.read()
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(update_text(text))

if not os.path.exists(backend_env):
    if os.path.exists(root_env):
        shutil.copyfile(root_env, backend_env)
    elif os.path.exists(backend_example):
        render_template(backend_example, backend_env)
    elif os.path.exists(root_example):
        render_template(root_example, backend_env)

for env_path in (backend_env, root_env):
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            raw = f.read()
        migrated = update_text(raw)
        if migrated != raw:
            with open(env_path, "w", encoding="utf-8", newline="\n") as f:
                f.write(migrated)
PYEOF

[ -f "$BACKEND_ENV" ] && chmod 600 "$BACKEND_ENV" 2>/dev/null || true
[ -f "$ROOT_ENV" ] && chmod 600 "$ROOT_ENV" 2>/dev/null || true

load_dotenv() {
    local env_file="$1"
    [ -f "$env_file" ] || return 0
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        local trimmed="${line#"${line%%[![:space:]]*}"}"
        case "$trimmed" in
            ""|\#*) continue ;;
        esac
        case "$trimmed" in
            *=*)
                local key="${trimmed%%=*}"
                local val="${trimmed#*=}"
                key="${key#"${key%%[![:space:]]*}"}"
                key="${key%"${key##*[![:space:]]}"}"
                val="${val#"${val%%[![:space:]]*}"}"
                val="${val%"${val##*[![:space:]]}"}"

                if ! printf '%s' "$key" | grep -Eq '^[A-Za-z_][A-Za-z0-9_]*$'; then
                    continue
                fi

                if [ ${#val} -ge 2 ]; then
                    case "$val" in
                        \"*\")
                            local inner="${val#\"}"
                            inner="${inner%\"}"
                            case "$inner" in
                                *\"*) ;;
                                *) val="$inner" ;;
                            esac
                            ;;
                        \'*\')
                            local inner="${val#\'}"
                            inner="${inner%\'}"
                            case "$inner" in
                                *\'*) ;;
                                *) val="$inner" ;;
                            esac
                            ;;
                    esac
                fi

                if ! printenv "$key" >/dev/null 2>&1; then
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
    "$PYTHON_BIN" - "$port" <<'PYEOF'
import errno, socket, sys
port = int(sys.argv[1])

def _probe(family, host, v6only=False):
    c = None
    b = None
    try:
        c = socket.socket(family, socket.SOCK_STREAM)
        c.settimeout(0.15)
        if c.connect_ex((host, port)) == 0:
            return True
    except OSError:
        pass
    finally:
        if c is not None:
            c.close()
    try:
        b = socket.socket(family, socket.SOCK_STREAM)
        if v6only and hasattr(socket, "IPV6_V6ONLY"):
            b.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        b.bind((host, port))
        return False
    except OSError as exc:
        if exc.errno in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
            return False
        return True
    finally:
        if b is not None:
            b.close()

busy = _probe(socket.AF_INET, "127.0.0.1")
if not busy and getattr(socket, "has_ipv6", False):
    busy = _probe(socket.AF_INET6, "::1", v6only=True)
sys.exit(0 if busy else 1)
PYEOF
}

find_free_web_port() {
    local exclude_port="${1:-8000}"
    local p
    for p in $(seq 3000 3100); do
        if [ "$p" -eq "$exclude_port" ]; then
            continue
        fi
        if ! port_in_use "$p"; then
            printf '%s\n' "$p"
            return 0
        fi
    done
    "$PYTHON_BIN" - "$exclude_port" <<'PYEOF'
import socket, sys
exclude = int(sys.argv[1])
for _ in range(20):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    finally:
        s.close()
    if port != exclude:
        print(port)
        sys.exit(0)
sys.exit(1)
PYEOF
}

backend_healthy() {
    local port="$1"
    "$PYTHON_BIN" - "$port" <<'PYEOF'
import json, sys, urllib.request
port = int(sys.argv[1])
try:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        ok = (data.get("status") == "ok" and data.get("service") == "colab-agent-ide-backend")
        sys.exit(0 if ok else 1)
except Exception:
    sys.exit(1)
PYEOF
}

frontend_healthy() {
    local port="$1"
    "$PYTHON_BIN" - "$port" <<'PYEOF'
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

for p in $(seq 3000 3050); do
    if [ "$p" -eq "$BACKEND_PORT" ]; then
        continue
    fi
    if port_in_use "$p" && frontend_healthy "$p"; then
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
        LSOF_LINE="$(lsof -nP -iTCP:"$BACKEND_PORT" -sTCP:LISTEN 2>/dev/null | awk 'NR==2 {print $1 " (PID " $2 ")"}' || true)"
        if [ -n "$LSOF_LINE" ]; then
            CONFLICT_INFO="$LSOF_LINE"
        fi
    fi
    if [ "$CONFLICT_INFO" = "unknown process" ] && command -v ss >/dev/null 2>&1; then
        SS_LINE="$(ss -ltnp "sport = :$BACKEND_PORT" 2>/dev/null | awk 'NR==2 {print $0}' || true)"
        if [ -n "$SS_LINE" ]; then
            CONFLICT_INFO="$SS_LINE"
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
        "$PYTHON_BIN" -m venv "$VENV_DIR"
    fi

    REQ_FILE="$BACKEND_DIR/requirements-runtime.txt"
    if [ ! -f "$REQ_FILE" ]; then
        REQ_FILE="$BACKEND_DIR/requirements.txt"
    fi

    if ! "$VENV_PYTHON" -c "import fastapi, uvicorn, pydantic, pydantic_settings, httpx, itsdangerous, cryptography, dotenv, websockets" >/dev/null 2>&1; then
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
    WEB_PORT="$(find_free_web_port "$BACKEND_PORT" || true)"
    if [ -z "$WEB_PORT" ]; then
        echo "[ColabForge] ERROR: No free TCP port could be allocated for the ColabForge UI." >&2
        exit 1
    fi
fi

export NEXT_PUBLIC_API_URL="http://127.0.0.1:$BACKEND_PORT"
export NEXT_PUBLIC_WS_URL="ws://127.0.0.1:$BACKEND_PORT/ws/agent"
export LOCAL_AUTH_CALLBACK_URL="http://127.0.0.1:$BACKEND_PORT/auth/callback"
export FRONTEND_ORIGIN="http://127.0.0.1:$WEB_PORT"
ALLOWED_ORIGINS="$("$PYTHON_BIN" - "$WEB_PORT" "${ALLOWED_ORIGINS:-}" <<'PYEOF'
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
export ALLOWED_ORIGINS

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
if [ "$(uname -s)" = "Darwin" ]; then
    PROFILE_DIR="$HOME/Library/Application Support/ColabForge/app-profile"
else
    PROFILE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/colabforge/app-profile"
fi

find_browser_exe() {
    for mac_bin in \
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
        "$HOME/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
        "/Applications/Chromium.app/Contents/MacOS/Chromium" \
        "$HOME/Applications/Chromium.app/Contents/MacOS/Chromium" \
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge" \
        "$HOME/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge" \
        "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser" \
        "$HOME/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"; do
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

escape_pgrep_pattern() {
    printf '%s' "$1" | sed 's/[][(){}.+*?^$\\|]/\\&/g'
}

BROWSER_EXE=""
if BROWSER_EXE="$(find_browser_exe)"; then
    mkdir -p "$PROFILE_DIR"
    PROFILE_PATTERN="--user-data-dir=$(escape_pgrep_pattern "$PROFILE_DIR")"
    "$BROWSER_EXE" \
        --app="$APP_URL" \
        --user-data-dir="$PROFILE_DIR" \
        --window-size=1440,920 \
        --no-first-run \
        --no-default-browser-check &
    APP_PID="$!"

    i=0
    while [ "$i" -lt 16 ]; do
        if command -v pgrep >/dev/null 2>&1 && pgrep -f -- "$PROFILE_PATTERN" >/dev/null 2>&1; then
            break
        fi
        sleep 0.5
        i=$((i + 1))
    done

    while kill -0 "$APP_PID" 2>/dev/null || { command -v pgrep >/dev/null 2>&1 && pgrep -f -- "$PROFILE_PATTERN" >/dev/null 2>&1; }; do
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
    if [ -n "$STARTED_BACKEND_PID" ] || [ -n "$STARTED_FRONTEND_PID" ]; then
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
    else
        echo "[ColabForge] Opened $APP_URL in your browser."
    fi
fi
