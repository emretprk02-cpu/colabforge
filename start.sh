#!/usr/bin/env bash
# ==============================================================================
# Colab Agent IDE (v2.0) -- Single-command Linux/macOS launcher
# Zero Client Secrets: authenticates via Centralized Auth Proxy (AUTH_PROXY_URL).
# Usage:
#   ./start.sh [--backend-port 8000] [--web-port 3000] [--skip-install]
#   ./start.sh --docker
# ==============================================================================

set -euo pipefail

SOURCE="${BASH_SOURCE[0]:-$0}"
while [[ -L "${SOURCE}" ]]; do
  DIR="$(cd -P "$(dirname "${SOURCE}")" && pwd)"
  TARGET="$(readlink "${SOURCE}")"
  if [[ "${TARGET}" == /* ]]; then
    SOURCE="${TARGET}"
  else
    SOURCE="${DIR}/${TARGET}"
  fi
done
ROOT_DIR="$(cd -P "$(dirname "${SOURCE}")" && pwd)"

BACKEND_DIR="${ROOT_DIR}/backend"
WEB_DIR="${ROOT_DIR}/apps/web"
ROOT_ENV="${ROOT_DIR}/.env"
ROOT_ENV_EXAMPLE="${ROOT_DIR}/.env.example"
BACKEND_ENV="${BACKEND_DIR}/.env"
BACKEND_ENV_EXAMPLE="${BACKEND_DIR}/.env.example"

USE_DOCKER=0
SKIP_INSTALL=0
BACKEND_PORT=8000
WEB_PORT=3000
WEB_PORT_EXPLICIT=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --docker)
      USE_DOCKER=1
      shift
      ;;
    --skip-install)
      SKIP_INSTALL=1
      shift
      ;;
    --backend-port)
      BACKEND_PORT="${2:?Missing value for --backend-port}"
      shift 2
      ;;
    --backend-port=*)
      BACKEND_PORT="${1#*=}"
      shift
      ;;
    --web-port)
      WEB_PORT="${2:?Missing value for --web-port}"
      WEB_PORT_EXPLICIT=1
      shift 2
      ;;
    --web-port=*)
      WEB_PORT="${1#*=}"
      WEB_PORT_EXPLICIT=1
      shift
      ;;
    -h|--help)
      echo "Usage: ./start.sh [--docker] [--skip-install] [--backend-port PORT] [--web-port PORT]"
      exit 0
      ;;
    *)
      echo "[colab-agent-ide] Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

validate_port() {
  local label="$1"
  local val="$2"
  if ! [[ "${val}" =~ ^[0-9]+$ ]] || (( 10#${val} < 1024 || 10#${val} > 65535 )); then
    echo "[colab-agent-ide] ERROR: ${label} must be an integer between 1024 and 65535 (got '${val}')." >&2
    exit 1
  fi
  printf -v "$3" '%d' "$((10#${val}))"
}

validate_port "--backend-port" "${BACKEND_PORT}" BACKEND_PORT
validate_port "--web-port" "${WEB_PORT}" WEB_PORT

if [[ "${WEB_PORT_EXPLICIT}" -eq 1 && "${BACKEND_PORT}" -eq "${WEB_PORT}" ]]; then
  echo "[colab-agent-ide] ERROR: --backend-port and --web-port must be different." >&2
  exit 1
fi

log_info() {
  printf '\033[0;36m[colab-agent-ide]\033[0m %s\n' "$1"
}

log_warn() {
  printf '\033[0;33m[colab-agent-ide] WARNING:\033[0m %s\n' "$1"
}

find_python_bin() {
  local cand=""
  for cand in python3.12 python3.11 python3.13 python3 python; do
    if command -v "${cand}" >/dev/null 2>&1; then
      if "${cand}" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >/dev/null 2>&1; then
        command -v "${cand}"
        return 0
      fi
    fi
  done
  return 1
}

find_any_python_bin() {
  local cand=""
  for cand in python3.12 python3.11 python3.13 python3 python; do
    if command -v "${cand}" >/dev/null 2>&1; then
      if "${cand}" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 6) else 1)" >/dev/null 2>&1; then
        command -v "${cand}"
        return 0
      fi
    fi
  done
  return 1
}

PYTHON_BIN="$(find_python_bin || true)"
ENV_PYTHON_BIN="${PYTHON_BIN:-$(find_any_python_bin || true)}"

check_node_version() {
  if ! command -v node >/dev/null 2>&1 || ! command -v npm >/dev/null 2>&1; then
    return 1
  fi
  local ver_raw=""
  ver_raw="$(node -v 2>/dev/null || true)"
  "${PYTHON_BIN}" - "${ver_raw}" <<'PY'
import re, sys
raw = sys.argv[1].strip()
m = re.match(r"^v(\d+)\.(\d+)\.(\d+)", raw)
if not m:
    sys.exit(1)
major, minor = int(m.group(1)), int(m.group(2))
sys.exit(0 if (major > 18 or (major == 18 and minor >= 18)) else 1)
PY
}

generate_secret() {
  if [[ -n "${ENV_PYTHON_BIN}" ]]; then
    "${ENV_PYTHON_BIN}" -c "import secrets; print(secrets.token_urlsafe(36))"
  elif command -v openssl >/dev/null 2>&1; then
    openssl rand -base64 36 | tr '+/' '-_' | tr -d '=\n'
    printf '\n'
  else
    echo "[colab-agent-ide] ERROR: python3 or openssl is required to generate secrets." >&2
    exit 1
  fi
}

init_or_migrate_env() {
  local root_env="$1"
  local root_example="$2"
  local backend_env="$3"
  local backend_example="$4"
  local session_secret="$5"
  local watchdog_secret="$6"
  if [[ -n "${ENV_PYTHON_BIN}" ]]; then
    "${ENV_PYTHON_BIN}" - "$root_env" "$root_example" "$backend_env" "$backend_example" "$session_secret" "$watchdog_secret" <<'PY'
import os, pathlib, re, shutil, sys

os.umask(0o077)
root_env, root_example, backend_env, backend_example, s_key, w_key = sys.argv[1:7]
default_proxy = "https://auth-proxy-steel.vercel.app"

def update_text(text: str) -> str:
    text = re.sub(
        r'(?m)^SESSION_SECRET_KEY=(?:["\']?)replace-with-[^\r\n]*(\r?)$',
        rf"SESSION_SECRET_KEY={s_key}\1",
        text,
    )
    text = re.sub(
        r'(?m)^WATCHDOG_SHARED_SECRET=(?:["\']?)replace-with-[^\r\n]*(\r?)$',
        rf"WATCHDOG_SHARED_SECRET={w_key}\1",
        text,
    )
    text = re.sub(
        r'(?m)^AUTH_PROXY_URL=(?:["\']?)https://auth\.colab-agent\.workers\.dev/?(?:["\']?)[ \t]*(\r?)$',
        rf"AUTH_PROXY_URL={default_proxy}\1",
        text,
    )
    return text

def render_template(tpl_path: str, out_path: str) -> None:
    text = pathlib.Path(tpl_path).read_text(encoding="utf-8")
    pathlib.Path(out_path).write_text(update_text(text), encoding="utf-8")

if not os.path.exists(backend_env):
    if os.path.exists(root_env):
        shutil.copyfile(root_env, backend_env)
    elif os.path.exists(backend_example):
        render_template(backend_example, backend_env)
    elif os.path.exists(root_example):
        render_template(root_example, backend_env)

if not os.path.exists(root_env) and os.path.exists(root_example):
    render_template(root_example, root_env)

for env_path in (backend_env, root_env):
    if os.path.exists(env_path):
        raw = pathlib.Path(env_path).read_text(encoding="utf-8")
        updated = update_text(raw)
        if updated != raw:
            pathlib.Path(env_path).write_text(updated, encoding="utf-8")
PY
  else
    (
      umask 077
      migrate_env_awk() {
        local src="$1"
        local dst="$2"
        local tmp="${dst}.tmp.$$"
        awk -v s_key="${session_secret}" -v w_key="${watchdog_secret}" -v proxy="https://auth-proxy-steel.vercel.app" '
          {
            cr = ""
            line = $0
            if (substr(line, length(line), 1) == "\r") {
              cr = "\r"
              line = substr(line, 1, length(line) - 1)
            }
            if (line ~ /^SESSION_SECRET_KEY=(["\047]?)replace-with-/) {
              print "SESSION_SECRET_KEY=" s_key cr
            } else if (line ~ /^WATCHDOG_SHARED_SECRET=(["\047]?)replace-with-/) {
              print "WATCHDOG_SHARED_SECRET=" w_key cr
            } else if (line ~ /^AUTH_PROXY_URL=(["\047]?)https:\/\/auth\.colab-agent\.workers\.dev\/?(["\047]?)[ \t]*$/) {
              print "AUTH_PROXY_URL=" proxy cr
            } else {
              print $0
            }
          }
        ' "$src" > "$tmp"
        if [[ -f "$dst" ]] && cmp -s "$tmp" "$dst"; then
          rm -f "$tmp"
        else
          mv "$tmp" "$dst"
        fi
      }
      if [[ ! -f "${backend_env}" ]]; then
        if [[ -f "${root_env}" ]]; then
          cp "${root_env}" "${backend_env}"
        elif [[ -f "${backend_example}" ]]; then
          migrate_env_awk "${backend_example}" "${backend_env}"
        elif [[ -f "${root_example}" ]]; then
          migrate_env_awk "${root_example}" "${backend_env}"
        fi
      fi
      if [[ ! -f "${root_env}" && -f "${root_example}" ]]; then
        migrate_env_awk "${root_example}" "${root_env}"
      fi
      for env_path in "${backend_env}" "${root_env}"; do
        if [[ -f "${env_path}" ]]; then
          migrate_env_awk "${env_path}" "${env_path}"
        fi
      done
    )
  fi
  [[ -f "${backend_env}" ]] && chmod 600 "${backend_env}" 2>/dev/null || true
  [[ -f "${root_env}" ]] && chmod 600 "${root_env}" 2>/dev/null || true
}

load_dotenv() {
  local env_file="$1"
  [[ -f "${env_file}" ]] || return 0
  while IFS= read -r line || [[ -n "${line}" ]]; do
    line="${line%$'\r'}"
    local trimmed="${line#"${line%%[![:space:]]*}"}"
    [[ -z "${trimmed}" || "${trimmed}" == \#* ]] && continue
    [[ "${trimmed}" == *=* ]] || continue

    local key="${trimmed%%=*}"
    local val="${trimmed#*=}"
    key="${key#"${key%%[![:space:]]*}"}"
    key="${key%"${key##*[![:space:]]}"}"
    val="${val#"${val%%[![:space:]]*}"}"
    val="${val%"${val##*[![:space:]]}"}"

    if ! printf '%s' "${key}" | grep -Eq '^[A-Za-z_][A-Za-z0-9_]*$'; then
      continue
    fi

    if [[ ${#val} -ge 2 ]]; then
      if [[ "${val}" == \"*\" ]]; then
        local inner="${val:1:${#val}-2}"
        if [[ "${inner}" != *\"* ]]; then
          val="${inner}"
        fi
      elif [[ "${val}" == \'*\' ]]; then
        local inner="${val:1:${#val}-2}"
        if [[ "${inner}" != *\'* ]]; then
          val="${inner}"
        fi
      fi
    fi

    if ! printenv "${key}" >/dev/null 2>&1; then
      export "${key}=${val}"
    fi
  done < "${env_file}"
}

check_port_free() {
  local port="$1"
  "${PYTHON_BIN}" - "$port" <<'PY'
import errno, socket, sys
port = int(sys.argv[1])

def _probe_busy(family, host, v6only=False):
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

busy = _probe_busy(socket.AF_INET, "127.0.0.1")
if not busy and getattr(socket, "has_ipv6", False):
    busy = _probe_busy(socket.AF_INET6, "::1", v6only=True)
sys.exit(1 if busy else 0)
PY
}

find_free_web_port() {
  local exclude_port="${1:-8000}"
  local p=""
  for p in $(seq 3000 3100); do
    if [[ "${p}" -eq "${exclude_port}" ]]; then
      continue
    fi
    if check_port_free "${p}"; then
      printf '%s\n' "${p}"
      return 0
    fi
  done
  "${PYTHON_BIN}" - "${exclude_port}" <<'PY'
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
PY
}

# 1. Ensure .env configuration exists with real cryptographic local secrets (Zero Client Secrets)
GENERATED_SESSION_SECRET="$(generate_secret)"
GENERATED_WATCHDOG_SECRET="$(generate_secret)"
init_or_migrate_env "${ROOT_ENV}" "${ROOT_ENV_EXAMPLE}" "${BACKEND_ENV}" "${BACKEND_ENV_EXAMPLE}" "${GENERATED_SESSION_SECRET}" "${GENERATED_WATCHDOG_SECRET}"

if [[ "${USE_DOCKER}" -eq 1 ]]; then
  log_info "Starting Colab Agent IDE via Docker Compose..."
  cd "${ROOT_DIR}"
  exec docker compose up --build
fi

if [[ -z "${PYTHON_BIN}" ]]; then
  echo "[colab-agent-ide] ERROR: Python 3.11+ is required." >&2
  exit 1
fi

# Safely load environment variables from backend/.env and .env without overwriting caller env vars
load_dotenv "${BACKEND_ENV}"
load_dotenv "${ROOT_ENV}"

if [[ -z "${AUTH_PROXY_URL:-}" || "${AUTH_PROXY_URL}" == "https://auth.colab-agent.workers.dev" ]]; then
  export AUTH_PROXY_URL="https://auth-proxy-steel.vercel.app"
fi

# 2. Verify backend port and auto-select a free Web UI port unless explicitly overridden
if ! check_port_free "${BACKEND_PORT}"; then
  log_warn "Port ${BACKEND_PORT} is already in use on 127.0.0.1. Stop the conflicting process or rerun with: ./start.sh --backend-port 8001 --web-port ${WEB_PORT}"
  exit 1
fi
if [[ "${WEB_PORT_EXPLICIT}" -eq 1 ]]; then
  if [[ "${BACKEND_PORT}" -eq "${WEB_PORT}" ]]; then
    echo "[colab-agent-ide] ERROR: --backend-port and --web-port must be different." >&2
    exit 1
  fi
  if ! check_port_free "${WEB_PORT}"; then
    log_warn "Port ${WEB_PORT} is already in use on 127.0.0.1. Stop the conflicting process or rerun with: ./start.sh --backend-port ${BACKEND_PORT} --web-port 3001"
    exit 1
  fi
else
  if [[ "${WEB_PORT}" -eq "${BACKEND_PORT}" ]] || ! check_port_free "${WEB_PORT}"; then
    REQUESTED_WEB_PORT="${WEB_PORT}"
    WEB_PORT="$(find_free_web_port "${BACKEND_PORT}" || true)"
    if [[ -z "${WEB_PORT}" ]]; then
      echo "[colab-agent-ide] ERROR: No free TCP port could be allocated for the ColabForge UI." >&2
      exit 1
    fi
    log_info "Port ${REQUESTED_WEB_PORT} is already in use; automatically using free Web UI port ${WEB_PORT}."
  fi
fi

export NEXT_PUBLIC_API_URL="http://localhost:${BACKEND_PORT}"
export NEXT_PUBLIC_WS_URL="ws://localhost:${BACKEND_PORT}/ws/agent"
export LOCAL_AUTH_CALLBACK_URL="http://localhost:${BACKEND_PORT}/auth/callback"
export FRONTEND_ORIGIN="http://localhost:${WEB_PORT}"

ALLOWED_ORIGINS="$("${PYTHON_BIN}" - "${WEB_PORT}" "${ALLOWED_ORIGINS:-}" <<'PY'
import sys
web_port = sys.argv[1]
existing = sys.argv[2]
required = [
    f"http://localhost:{web_port}",
    f"http://127.0.0.1:{web_port}",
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
PY
)"
export ALLOWED_ORIGINS

# 3. Verify Node.js >= 18.18 toolchain
if ! check_node_version; then
  echo "[colab-agent-ide] ERROR: Node.js 18.18+ (and npm) is required." >&2
  exit 1
fi

# 4. Prepare Backend virtual environment
VENV_DIR="${BACKEND_DIR}/.venv"
VENV_PYTHON="${VENV_DIR}/bin/python"
if [[ ! -x "${VENV_PYTHON}" ]]; then
  log_info "Creating Python virtual environment at backend/.venv..."
  "${PYTHON_BIN}" -m venv "${VENV_DIR}"
fi

if [[ "${SKIP_INSTALL}" -eq 0 ]]; then
  log_info "Installing/verifying backend Python dependencies..."
  REQ_FILE="${BACKEND_DIR}/requirements-runtime.txt"
  if [[ ! -f "${REQ_FILE}" ]]; then
    REQ_FILE="${BACKEND_DIR}/requirements.txt"
  fi
  "${VENV_PYTHON}" -m pip install --disable-pip-version-check --prefer-binary --quiet -r "${REQ_FILE}"
fi

# 5. Prepare Frontend Node.js dependencies
if [[ "${SKIP_INSTALL}" -eq 0 && ! -d "${WEB_DIR}/node_modules" ]]; then
  log_info "Installing frontend npm dependencies in apps/web..."
  (cd "${WEB_DIR}" && npm install)
fi

# 6. Start Backend & Frontend concurrently with clean signal cleanup
BACKEND_PID=""
FRONTEND_PID=""

kill_pid_and_children() {
  local pid="$1"
  [[ -z "${pid}" ]] && return 0
  local child=""
  local children=""
  if command -v pgrep >/dev/null 2>&1; then
    children="$(pgrep -P "${pid}" 2>/dev/null || true)"
  elif command -v ps >/dev/null 2>&1; then
    children="$(ps -eo pid=,ppid= 2>/dev/null | awk -v p="${pid}" '$2 == p { print $1 }' || true)"
  fi
  for child in ${children}; do
    kill_pid_and_children "${child}"
  done
  if kill -0 "${pid}" 2>/dev/null; then
    kill "${pid}" 2>/dev/null || true
  fi
}

cleanup() {
  trap - EXIT INT TERM
  log_info "Stopping Colab Agent IDE services..."
  kill_pid_and_children "${FRONTEND_PID}"
  kill_pid_and_children "${BACKEND_PID}"
  wait 2>/dev/null || true
  log_info "Shutdown complete."
}

trap cleanup EXIT INT TERM

log_info "Starting FastAPI backend on http://127.0.0.1:${BACKEND_PORT} (Auth Proxy: ${AUTH_PROXY_URL}) ..."
(
  cd "${BACKEND_DIR}"
  exec "${VENV_PYTHON}" -m uvicorn app.main:app --host 127.0.0.1 --port "${BACKEND_PORT}" --reload
) &
BACKEND_PID=$!

# Wait briefly for backend /health
HEALTHY=0
for _ in $(seq 1 25); do
  if ! kill -0 "${BACKEND_PID}" 2>/dev/null; then
    echo "[colab-agent-ide] ERROR: Backend exited prematurely." >&2
    exit 1
  fi
  if "${VENV_PYTHON}" - "${BACKEND_PORT}" <<'PY' >/dev/null 2>&1
import json, sys, urllib.request
port = sys.argv[1]
with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as resp:
    data = json.loads(resp.read().decode("utf-8"))
    sys.exit(0 if data.get("status") == "ok" and data.get("service") == "colab-agent-ide-backend" else 1)
PY
  then
    HEALTHY=1
    break
  fi
  sleep 0.5
done

if [[ "${HEALTHY}" -eq 1 ]]; then
  log_info "Backend healthy at http://127.0.0.1:${BACKEND_PORT}/health"
else
  log_warn "Backend did not respond to /health yet; continuing frontend launch."
fi

log_info "Starting Next.js frontend on http://127.0.0.1:${WEB_PORT} ..."
(
  cd "${WEB_DIR}"
  if [[ -x "${WEB_DIR}/node_modules/.bin/next" ]]; then
    exec "${WEB_DIR}/node_modules/.bin/next" dev -H 127.0.0.1 -p "${WEB_PORT}"
  else
    exec npm exec -- next dev -H 127.0.0.1 -p "${WEB_PORT}"
  fi
) &
FRONTEND_PID=$!

echo ""
echo "================================================================="
echo "  Colab Agent IDE (v2.0) is running!"
echo "  Frontend   : http://localhost:${WEB_PORT}"
echo "  Backend    : http://127.0.0.1:${BACKEND_PORT}  (Health: /health)"
echo "  Auth Proxy : ${AUTH_PROXY_URL}"
echo "  Press Ctrl+C to stop both services cleanly."
echo "================================================================="
echo ""

while true; do
  if ! kill -0 "${BACKEND_PID}" 2>/dev/null; then
    break
  fi
  if ! kill -0 "${FRONTEND_PID}" 2>/dev/null; then
    break
  fi
  sleep 1
done
