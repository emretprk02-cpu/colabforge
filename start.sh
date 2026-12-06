#!/usr/bin/env bash
# ==============================================================================
# Colab Agent IDE (v2.0) — Single-command Linux/macOS launcher
# Zero Client Secrets: authenticates via Centralized Auth Proxy (AUTH_PROXY_URL).
# Usage:
#   ./start.sh [--backend-port 8000] [--web-port 3000] [--skip-install]
#   ./start.sh --docker
# ==============================================================================

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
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
      shift 2
      ;;
    --web-port=*)
      WEB_PORT="${1#*=}"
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
  if ! [[ "${val}" =~ ^[0-9]+$ ]] || (( val < 1024 || val > 65535 )); then
    echo "[colab-agent-ide] ERROR: ${label} must be an integer between 1024 and 65535 (got '${val}')." >&2
    exit 1
  fi
}

validate_port "--backend-port" "${BACKEND_PORT}"
validate_port "--web-port" "${WEB_PORT}"

if [[ "${BACKEND_PORT}" -eq "${WEB_PORT}" ]]; then
  echo "[colab-agent-ide] ERROR: --backend-port and --web-port must be different." >&2
  exit 1
fi

log_info() {
  printf '\033[0;36m[colab-agent-ide]\033[0m %s\n' "$1"
}

log_warn() {
  printf '\033[0;33m[colab-agent-ide] WARNING:\033[0m %s\n' "$1"
}

PYTHON_BIN="$(command -v python3 || command -v python || true)"
if [[ -z "${PYTHON_BIN}" ]]; then
  echo "[colab-agent-ide] ERROR: Python 3.12+ is required." >&2
  exit 1
fi

generate_secret() {
  "${PYTHON_BIN}" -c "import secrets; print(secrets.token_urlsafe(36))"
}

init_env_with_secrets() {
  local target_file="$1"
  local template_file="$2"
  local session_secret="$3"
  local watchdog_secret="$4"
  "${PYTHON_BIN}" - "$target_file" "$template_file" "$session_secret" "$watchdog_secret" <<'PY'
import pathlib, re, sys
target, template, s_key, w_key = sys.argv[1:5]
text = pathlib.Path(template).read_text(encoding="utf-8")
text = re.sub(r"(?m)^SESSION_SECRET_KEY=replace-with-.*$", f"SESSION_SECRET_KEY={s_key}", text)
text = re.sub(r"(?m)^WATCHDOG_SHARED_SECRET=replace-with-.*$", f"WATCHDOG_SHARED_SECRET={w_key}", text)
pathlib.Path(target).write_text(text, encoding="utf-8")
PY
  chmod 600 "${target_file}" 2>/dev/null || true
}

check_port_free() {
  local port="$1"
  "${PYTHON_BIN}" - "$port" <<'PY'
import socket, sys
port = int(sys.argv[1])
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
try:
    s.bind(("127.0.0.1", port))
except OSError:
    sys.exit(1)
finally:
    s.close()
PY
}

# 1. Ensure .env configuration exists with real cryptographic local secrets (Zero Client Secrets)
GENERATED_SESSION_SECRET=""
GENERATED_WATCHDOG_SECRET=""

if [[ ! -f "${BACKEND_ENV}" || ! -f "${ROOT_ENV}" ]]; then
  GENERATED_SESSION_SECRET="$(generate_secret)"
  GENERATED_WATCHDOG_SECRET="$(generate_secret)"
fi

if [[ ! -f "${BACKEND_ENV}" ]]; then
  if [[ -f "${ROOT_ENV}" ]]; then
    cp "${ROOT_ENV}" "${BACKEND_ENV}"
    chmod 600 "${BACKEND_ENV}" 2>/dev/null || true
    log_info "Copied root .env to backend/.env"
  elif [[ -f "${BACKEND_ENV_EXAMPLE}" ]]; then
    init_env_with_secrets "${BACKEND_ENV}" "${BACKEND_ENV_EXAMPLE}" "${GENERATED_SESSION_SECRET}" "${GENERATED_WATCHDOG_SECRET}"
    log_info "Created backend/.env with freshly generated cryptographic SESSION_SECRET_KEY and WATCHDOG_SHARED_SECRET."
  elif [[ -f "${ROOT_ENV_EXAMPLE}" ]]; then
    init_env_with_secrets "${BACKEND_ENV}" "${ROOT_ENV_EXAMPLE}" "${GENERATED_SESSION_SECRET}" "${GENERATED_WATCHDOG_SECRET}"
    log_info "Created backend/.env from .env.example with freshly generated cryptographic secrets."
  fi
fi

if [[ ! -f "${ROOT_ENV}" && -f "${ROOT_ENV_EXAMPLE}" ]]; then
  init_env_with_secrets "${ROOT_ENV}" "${ROOT_ENV_EXAMPLE}" "${GENERATED_SESSION_SECRET}" "${GENERATED_WATCHDOG_SECRET}"
  log_info "Created root .env with freshly generated cryptographic secrets."
fi

if [[ "${USE_DOCKER}" -eq 1 ]]; then
  log_info "Starting Colab Agent IDE via Docker Compose..."
  cd "${ROOT_DIR}"
  exec docker compose up --build
fi

# Safely load environment variables from .env and backend/.env without printing values
set -a
# shellcheck disable=SC1090
[[ -f "${ROOT_ENV}" ]] && source "${ROOT_ENV}"
# shellcheck disable=SC1090
[[ -f "${BACKEND_ENV}" ]] && source "${BACKEND_ENV}"
set +a

export AUTH_PROXY_URL="${AUTH_PROXY_URL:-https://auth.colab-agent.workers.dev}"
export NEXT_PUBLIC_API_URL="http://localhost:${BACKEND_PORT}"
export NEXT_PUBLIC_WS_URL="ws://localhost:${BACKEND_PORT}/ws/agent"
export LOCAL_AUTH_CALLBACK_URL="http://localhost:${BACKEND_PORT}/auth/callback"
export FRONTEND_ORIGIN="http://localhost:${WEB_PORT}"

DEFAULT_ORIGINS="http://localhost:${WEB_PORT},http://127.0.0.1:${WEB_PORT},tauri://localhost,http://tauri.localhost"
if [[ -z "${ALLOWED_ORIGINS:-}" ]]; then
  export ALLOWED_ORIGINS="${DEFAULT_ORIGINS}"
elif [[ "${ALLOWED_ORIGINS}" != *"http://localhost:${WEB_PORT}"* ]]; then
  export ALLOWED_ORIGINS="${ALLOWED_ORIGINS},http://localhost:${WEB_PORT},http://127.0.0.1:${WEB_PORT}"
fi

# 2. Verify port availability
if ! check_port_free "${BACKEND_PORT}"; then
  log_warn "Port ${BACKEND_PORT} is already in use on 127.0.0.1. Stop the conflicting process or rerun with: ./start.sh --backend-port 8001 --web-port ${WEB_PORT}"
  exit 1
fi
if ! check_port_free "${WEB_PORT}"; then
  log_warn "Port ${WEB_PORT} is already in use on 127.0.0.1. Stop the conflicting process or rerun with: ./start.sh --backend-port ${BACKEND_PORT} --web-port 3001"
  exit 1
fi

# 3. Verify Node.js toolchain
if ! command -v npm >/dev/null 2>&1; then
  echo "[colab-agent-ide] ERROR: Node.js 22+ (npm) is required." >&2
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
  "${VENV_PYTHON}" -m pip install --quiet -r "${BACKEND_DIR}/requirements.txt"
fi

# 5. Prepare Frontend Node.js dependencies
if [[ "${SKIP_INSTALL}" -eq 0 && ! -d "${WEB_DIR}/node_modules" ]]; then
  log_info "Installing frontend npm dependencies in apps/web..."
  (cd "${WEB_DIR}" && npm install)
fi

# 6. Start Backend & Frontend concurrently with clean signal cleanup
BACKEND_PID=""
FRONTEND_PID=""

cleanup() {
  log_info "Stopping Colab Agent IDE services..."
  if [[ -n "${FRONTEND_PID}" ]] && kill -0 "${FRONTEND_PID}" 2>/dev/null; then
    kill "${FRONTEND_PID}" 2>/dev/null || true
  fi
  if [[ -n "${BACKEND_PID}" ]] && kill -0 "${BACKEND_PID}" 2>/dev/null; then
    kill "${BACKEND_PID}" 2>/dev/null || true
  fi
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
  if "${VENV_PYTHON}" -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${BACKEND_PORT}/health', timeout=2)" >/dev/null 2>&1; then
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
  exec npm exec -- next dev -H 127.0.0.1 -p "${WEB_PORT}"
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

wait -n "${BACKEND_PID}" "${FRONTEND_PID}" 2>/dev/null || wait "${BACKEND_PID}" "${FRONTEND_PID}"
