#!/usr/bin/env python3
"""Independent 30-minute GPU protection watchdog OS daemon for Google Colab.

Design constraints:
- Strictly an independent OS process (``subprocess.Popen(..., start_new_session=True)``);
  NEVER uses ``threading.Thread`` inside the notebook Python kernel so kernel freezes,
  deadlocks, or OOMs cannot disable GPU auto-termination.
- Polls ``/tmp/agent_last_activity.ts`` every 15 seconds (``POLL_INTERVAL_SECONDS = 15``).
- At 25 minutes (1500s) idle: sends ``idle_warning_25m`` to backend ``POST /runtime/idle-signal``
  with ``X-Watchdog-Secret`` header. If activity subsequently resumes (``idle < 1500``), the
  warning state automatically resets.
- At 30 minutes (1800s) idle:
  1) Saves active workspace notebooks and runtime logs to ``/tmp/colab_agent_autosave/``,
  2) Sends ``runtime_auto_closed`` signal with saved artifact paths to backend,
  3) Terminates the isolated ``llama-server`` OS process,
  4) Calls ``from google.colab import runtime; runtime.unassign()`` to release GPU compute units.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

DEFAULT_ACTIVITY_FILE = "/tmp/agent_last_activity.ts"
DEFAULT_PID_FILE = "/tmp/agent_watchdog.pid"
DEFAULT_LOG_FILE = "/tmp/agent_watchdog.log"
DEFAULT_LLAMA_PID_FILE = "/tmp/llama_server.pid"
DEFAULT_LLAMA_LOG_FILE = "/tmp/llama_server.log"
DEFAULT_WORKSPACE_DIR = "/content/workspace"
DEFAULT_AUTOSAVE_DIR = "/tmp/colab_agent_autosave"
DEFAULT_WATCHDOG_SECRET_ENV = "WATCHDOG_SHARED_SECRET"

POLL_INTERVAL_SECONDS = 15
WARNING_THRESHOLD_SECONDS = 1500  # 25 minutes
SHUTDOWN_THRESHOLD_SECONDS = 1800  # 30 minutes
HTTP_POST_TIMEOUT_SECONDS = 15
HTTP_POST_RETRIES = 3

WatchdogAction = Literal["none", "reset_warning", "warn_25m", "shutdown_30m"]


def resolve_watchdog_secret(
    explicit_secret: str | None = None,
    secret_env_var: str = DEFAULT_WATCHDOG_SECRET_ENV,
) -> str | None:
    """Resolve watchdog shared secret from explicit in-process arg or environment variable.

    CLI callers should pass secrets exclusively via ``WATCHDOG_SHARED_SECRET`` (or the variable
    named by ``--watchdog-secret-env``) so secrets never appear in ``ps aux``.
    """
    raw = explicit_secret
    if not raw:
        env_name = secret_env_var.strip() if secret_env_var else DEFAULT_WATCHDOG_SECRET_ENV
        raw = os.environ.get(env_name)
    if not raw:
        return None
    cleaned = raw.strip()
    return cleaned or None


def resolve_backend_url(explicit_url: str | None = None) -> str | None:
    """Resolve backend base URL from explicit CLI arg, COLAB_AGENT_BACKEND_URL, or BACKEND_URL."""
    raw = (
        explicit_url
        or os.environ.get("COLAB_AGENT_BACKEND_URL")
        or os.environ.get("BACKEND_URL")
    )
    if not raw:
        return None
    cleaned = raw.strip()
    return cleaned or None


@dataclass(frozen=True)
class WatchdogDecision:
    action: WatchdogAction
    idle_seconds: int
    remaining_seconds: int
    next_warning_sent: bool


@dataclass(frozen=True)
class AutosaveArtifacts:
    saved_notebook_path: str | None
    saved_log_path: str
    autosave_dir: str
    notebook_count: int


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log(message: str) -> None:
    sys.stderr.write(f"[{_utc_now_iso()}] [watchdog_daemon] {message}\n")
    sys.stderr.flush()


def _write_text_atomic(path: Path, content: str) -> None:
    """Atomically write content via temporary file + os.replace to prevent partial reads."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def touch_activity_file(
    activity_file: str | Path = DEFAULT_ACTIVITY_FILE,
    timestamp: float | None = None,
) -> float:
    """Atomically write current (or specified) Unix timestamp to the activity file."""
    ts = float(time.time() if timestamp is None else timestamp)
    _write_text_atomic(Path(activity_file), f"{ts:.6f}\n")
    return ts


def read_last_activity_ts(
    activity_file: str | Path = DEFAULT_ACTIVITY_FILE,
    initialize_if_missing: bool = True,
) -> float:
    """Read Unix timestamp from ``/tmp/agent_last_activity.ts``; initialize if absent."""
    path = Path(activity_file)
    if not path.exists():
        if initialize_if_missing:
            return touch_activity_file(path)
        raise FileNotFoundError(f"Activity timestamp file not found: '{path}'")

    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        if initialize_if_missing:
            return touch_activity_file(path)
        raise ValueError(f"Activity timestamp file '{path}' is empty.")

    try:
        ts = float(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid timestamp value '{raw}' in '{path}'") from exc

    if ts <= 0:
        raise ValueError(f"Timestamp in '{path}' must be positive, got {ts}.")
    now = time.time()
    if ts > now:
        ts = now
    return ts


def evaluate_watchdog_state(
    idle_seconds: float,
    warning_sent: bool,
    warning_threshold: int = WARNING_THRESHOLD_SECONDS,
    shutdown_threshold: int = SHUTDOWN_THRESHOLD_SECONDS,
) -> WatchdogDecision:
    """Pure state-transition evaluator for 25-minute warning and 30-minute auto-shutdown."""
    if warning_threshold <= 0 or shutdown_threshold <= warning_threshold:
        raise ValueError(
            f"Invalid thresholds: warning={warning_threshold}s must be positive and < shutdown={shutdown_threshold}s."
        )

    clamped_idle = max(0.0, float(idle_seconds))
    idle_int = int(clamped_idle)
    remaining_int = max(0, int(shutdown_threshold - clamped_idle))

    if clamped_idle >= shutdown_threshold:
        return WatchdogDecision(
            action="shutdown_30m",
            idle_seconds=idle_int,
            remaining_seconds=0,
            next_warning_sent=True,
        )

    if clamped_idle >= warning_threshold:
        if not warning_sent:
            return WatchdogDecision(
                action="warn_25m",
                idle_seconds=idle_int,
                remaining_seconds=remaining_int,
                next_warning_sent=True,
            )
        return WatchdogDecision(
            action="none",
            idle_seconds=idle_int,
            remaining_seconds=remaining_int,
            next_warning_sent=True,
        )

    if warning_sent:
        return WatchdogDecision(
            action="reset_warning",
            idle_seconds=idle_int,
            remaining_seconds=remaining_int,
            next_warning_sent=False,
        )

    return WatchdogDecision(
        action="none",
        idle_seconds=idle_int,
        remaining_seconds=remaining_int,
        next_warning_sent=False,
    )


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        process_query_limited_info = 0x1000
        still_active = 259
        handle = ctypes.windll.kernel32.OpenProcess(process_query_limited_info, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == still_active
            return False
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def read_pid_file(pid_file: str | Path) -> int | None:
    path = Path(pid_file)
    if not path.exists():
        return None
    try:
        pid = int(path.read_text(encoding="utf-8").strip())
        return pid if pid > 0 else None
    except (OSError, ValueError):
        return None


def _pid_matches_cmdline(pid: int, expected_substr: str | None) -> bool:
    if not expected_substr:
        return True
    cmdline_path = Path(f"/proc/{pid}/cmdline")
    if not cmdline_path.exists():
        return True
    try:
        raw = cmdline_path.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="replace")
    except OSError:
        return False
    return expected_substr in raw


def _terminate_process_pid(
    pid: int,
    grace_seconds: float = 8.0,
    *,
    expected_cmdline_substr: str | None = None,
) -> bool:
    """Terminate an OS process (group on POSIX) with SIGTERM -> grace -> SIGKILL."""
    if not is_pid_alive(pid):
        return True

    if os.name == "posix" and not _pid_matches_cmdline(pid, expected_cmdline_substr):
        _log(
            f"Refusing to kill PID {pid}: /proc/{pid}/cmdline does not match '{expected_cmdline_substr}'."
        )
        return False

    def _send(force: bool) -> None:
        if os.name == "posix":
            sig = signal.SIGKILL if force else signal.SIGTERM
            try:
                os.killpg(os.getpgid(pid), sig)
                return
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    return
        else:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                return

    _send(force=False)
    deadline = time.monotonic() + max(0.5, grace_seconds)
    while time.monotonic() < deadline:
        if not is_pid_alive(pid):
            return True
        time.sleep(0.25)

    _send(force=True)
    kill_deadline = time.monotonic() + 3.0
    while time.monotonic() < kill_deadline:
        if not is_pid_alive(pid):
            return True
        time.sleep(0.2)
    return not is_pid_alive(pid)


def stop_managed_llama_server(llama_pid_file: str | Path = DEFAULT_LLAMA_PID_FILE) -> bool:
    """Stop the isolated ``llama-server`` process before unassigning the Colab GPU runtime."""
    pid_path = Path(llama_pid_file)
    pid = read_pid_file(pid_path)
    if pid is None:
        return True
    _log(f"Stopping llama-server OS process (PID {pid}) before runtime shutdown...")
    stopped = _terminate_process_pid(
        pid,
        grace_seconds=8.0,
        expected_cmdline_substr="llama-server",
    )
    pid_path.unlink(missing_ok=True)
    _log(f"llama-server PID {pid} stop status: {stopped}")
    return stopped


def save_workspace_and_logs(
    autosave_dir: str | Path = DEFAULT_AUTOSAVE_DIR,
    workspace_dir: str | Path = DEFAULT_WORKSPACE_DIR,
    notebook_path: str | Path | None = None,
    llama_log_file: str | Path = DEFAULT_LLAMA_LOG_FILE,
    watchdog_log_file: str | Path = DEFAULT_LOG_FILE,
) -> AutosaveArtifacts:
    """Persist active notebooks/workspace snapshot and runtime logs before runtime shutdown."""
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    session_dir = Path(autosave_dir).expanduser().resolve() / f"autosave_{stamp}"
    session_dir.mkdir(parents=True, exist_ok=True)

    saved_notebooks: list[Path] = []

    # 1. Back up explicit notebook path if supplied and present (never follow symlinks)
    if notebook_path:
        nb_src = Path(notebook_path).expanduser()
        if nb_src.is_file() and not nb_src.is_symlink():
            nb_dst = session_dir / nb_src.name
            shutil.copy2(nb_src, nb_dst)
            saved_notebooks.append(nb_dst)

    # 2. Scan workspace directory for .ipynb notebooks (skip symlinks and escapes)
    ws_path = Path(workspace_dir).expanduser()
    if ws_path.is_dir() and not ws_path.is_symlink():
        ws_resolved = ws_path.resolve()
        nb_backup_dir = session_dir / "workspace_notebooks"
        for src in sorted(ws_path.rglob("*.ipynb")):
            if src.is_symlink() or not src.is_file():
                continue
            try:
                src_resolved = src.resolve()
                src_resolved.relative_to(ws_resolved)
            except (OSError, ValueError):
                continue
            rel = src.relative_to(ws_path)
            dst = nb_backup_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            saved_notebooks.append(dst)

        # Also archive modified workspace files into a compressed tarball excluding symlinks (50 MiB cap)
        MAX_WORKSPACE_ARCHIVE_BYTES = 50 * 1024 * 1024
        ws_entries = [p for p in ws_path.iterdir() if not p.is_symlink()]
        if ws_entries:
            archive_path = session_dir / "workspace_snapshot.tar.gz"
            archived_bytes = 0

            def _skip_symlinks(tarinfo: tarfile.TarInfo) -> tarfile.TarInfo | None:
                if tarinfo.issym() or tarinfo.islnk():
                    return None
                return tarinfo

            with tarfile.open(archive_path, "w:gz") as tar:
                for entry in sorted(ws_path.rglob("*")):
                    if entry.is_symlink() or not entry.is_file():
                        continue
                    try:
                        entry.resolve().relative_to(ws_resolved)
                        file_size = entry.stat().st_size
                    except (OSError, ValueError):
                        continue
                    if archived_bytes + file_size > MAX_WORKSPACE_ARCHIVE_BYTES:
                        _log(
                            f"Workspace snapshot archive reached 50 MiB cap; skipping '{entry}'."
                        )
                        continue
                    arcname = str(Path(ws_path.name) / entry.relative_to(ws_path))
                    tar.add(entry, arcname=arcname, recursive=False, filter=_skip_symlinks)
                    archived_bytes += file_size

    saved_notebook_str: str | None = None
    if len(saved_notebooks) == 1:
        saved_notebook_str = str(saved_notebooks[0])
    elif len(saved_notebooks) > 1:
        saved_notebook_str = str(session_dir / "workspace_notebooks")
    elif (session_dir / "workspace_snapshot.tar.gz").exists():
        saved_notebook_str = str(session_dir / "workspace_snapshot.tar.gz")

    # 3. Consolidate llama-server and watchdog logs (never follow symlinks)
    consolidated_log = session_dir / "runtime_shutdown.log"
    with consolidated_log.open("w", encoding="utf-8") as out_fh:
        out_fh.write(f"Colab Agent IDE Watchdog Autosave Log ({_utc_now_iso()})\n")
        out_fh.write(f"Autosave directory: {session_dir}\n")
        out_fh.write(f"Notebooks backed up: {len(saved_notebooks)}\n\n")

        for label, src_log in (
            ("llama-server log", Path(llama_log_file)),
            ("watchdog daemon log", Path(watchdog_log_file)),
        ):
            out_fh.write(f"===== {label}: {src_log} =====\n")
            if src_log.is_file() and not src_log.is_symlink():
                try:
                    content = src_log.read_text(encoding="utf-8", errors="replace")
                    out_fh.write(content)
                    if content and not content.endswith("\n"):
                        out_fh.write("\n")
                except OSError as exc:
                    out_fh.write(f"[Could not read {src_log}: {exc}]\n")
            else:
                out_fh.write("[Log file not present]\n")
            out_fh.write("\n")

    return AutosaveArtifacts(
        saved_notebook_path=saved_notebook_str,
        saved_log_path=str(consolidated_log),
        autosave_dir=str(session_dir),
        notebook_count=len(saved_notebooks),
    )


def _is_loopback_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url.strip())
    host = (parsed.hostname or "").lower().rstrip(".")
    return host in ("localhost", "127.0.0.1", "::1")


def _is_running_on_colab() -> bool:
    return bool(
        os.environ.get("COLAB_RELEASE_TAG")
        or os.environ.get("COLAB_GPU")
        or os.path.isdir("/content/sample_data")
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTP redirects on watchdog idle-signal requests so secrets are never forwarded."""

    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_307

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Blocked HTTP {code} redirect to {newurl}",
            headers,  # type: ignore[arg-type]
            fp,  # type: ignore[arg-type]
        )


def send_idle_signal(
    backend_url: str | None,
    watchdog_secret: str | None,
    payload: dict[str, object],
    timeout: int = HTTP_POST_TIMEOUT_SECONDS,
) -> bool:
    """Send structured IdleSignalRequest JSON to backend ``POST {backend_url}/runtime/idle-signal``."""
    if not backend_url or not backend_url.strip():
        _log(f"Backend URL not configured; skipping remote idle-signal delivery for {payload.get('event')}.")
        return False

    cleaned_url = backend_url.strip()
    parsed = urllib.parse.urlsplit(cleaned_url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        _log(f"Invalid backend URL '{backend_url}'; skipping remote idle-signal delivery.")
        return False
    if parsed.username is not None or parsed.password is not None:
        _log("Refusing backend URL containing userinfo credentials for idle-signal delivery.")
        return False

    is_loopback = _is_loopback_url(cleaned_url)
    if is_loopback and _is_running_on_colab():
        _log(
            f"Skipping unreachable loopback backend URL '{backend_url}' from inside Colab VM "
            f"for {payload.get('event')}."
        )
        return False
    if not is_loopback and scheme != "https":
        _log(f"Refusing non-HTTPS non-loopback backend URL '{backend_url}' for idle-signal delivery.")
        return False

    endpoint = f"{cleaned_url.rstrip('/')}/runtime/idle-signal"
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "colab-agent-ide-watchdog/2.0",
    }
    if watchdog_secret:
        headers["X-Watchdog-Secret"] = watchdog_secret.strip()

    opener = urllib.request.build_opener(_NoRedirectHandler())
    for attempt in range(1, HTTP_POST_RETRIES + 1):
        req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
        try:
            with opener.open(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if 200 <= status < 300:
                    _log(f"Delivered '{payload.get('event')}' to {endpoint} (HTTP {status}).")
                    return True
                _log(f"Unexpected HTTP {status} delivering '{payload.get('event')}' to {endpoint}.")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            _log(
                f"HTTP {exc.code} delivering '{payload.get('event')}' to {endpoint} "
                f"(attempt {attempt}/{HTTP_POST_RETRIES}): {detail}"
            )
            if 300 <= exc.code < 400 or exc.code in {400, 401, 403, 422}:
                return False
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            _log(
                f"Network error delivering '{payload.get('event')}' to {endpoint} "
                f"(attempt {attempt}/{HTTP_POST_RETRIES}): {exc}"
            )

        if attempt < HTTP_POST_RETRIES:
            time.sleep(min(5.0, float(attempt)))

    return False


def unassign_colab_runtime() -> bool:
    """Release the Google Colab GPU runtime via ``from google.colab import runtime; runtime.unassign()``."""
    _log("Invoking google.colab.runtime.unassign() to terminate GPU session...")
    try:
        from google.colab import runtime  # type: ignore[import-not-found]
    except ImportError:
        _log("google.colab.runtime module unavailable (not running inside a Colab VM).")
        return False

    try:
        runtime.unassign()
        return True
    except Exception as exc:
        _log(f"google.colab.runtime.unassign() failed: {exc}")
        return False


def run_daemon_loop(
    activity_file: str | Path = DEFAULT_ACTIVITY_FILE,
    pid_file: str | Path = DEFAULT_PID_FILE,
    log_file: str | Path = DEFAULT_LOG_FILE,
    llama_pid_file: str | Path = DEFAULT_LLAMA_PID_FILE,
    llama_log_file: str | Path = DEFAULT_LLAMA_LOG_FILE,
    workspace_dir: str | Path = DEFAULT_WORKSPACE_DIR,
    autosave_dir: str | Path = DEFAULT_AUTOSAVE_DIR,
    notebook_path: str | Path | None = None,
    backend_url: str | None = None,
    watchdog_secret: str | None = None,
    watchdog_secret_env: str = DEFAULT_WATCHDOG_SECRET_ENV,
    poll_interval: int = POLL_INTERVAL_SECONDS,
    warning_threshold: int = WARNING_THRESHOLD_SECONDS,
    shutdown_threshold: int = SHUTDOWN_THRESHOLD_SECONDS,
) -> int:
    """Main independent OS daemon polling loop (runs until 30m timeout or SIGTERM/SIGINT)."""
    pid_path = Path(pid_file)
    activity_path = Path(activity_file)
    effective_backend_url = resolve_backend_url(backend_url)
    effective_secret = resolve_watchdog_secret(
        explicit_secret=watchdog_secret,
        secret_env_var=watchdog_secret_env,
    )
    stop_requested = False
    received_signum: int | None = None

    def _handle_stop_signal(signum: int, _frame: object) -> None:
        nonlocal stop_requested, received_signum
        received_signum = signum
        stop_requested = True

    signal.signal(signal.SIGTERM, _handle_stop_signal)
    signal.signal(signal.SIGINT, _handle_stop_signal)

    _write_text_atomic(pid_path, f"{os.getpid()}\n")
    read_last_activity_ts(activity_path, initialize_if_missing=True)

    _log(
        f"Watchdog daemon active (PID={os.getpid()}, poll={poll_interval}s, "
        f"warn={warning_threshold}s, shutdown={shutdown_threshold}s, activity_file={activity_path})."
    )

    warning_sent = False

    try:
        while not stop_requested:
            try:
                last_ts = read_last_activity_ts(activity_path, initialize_if_missing=True)
            except (OSError, ValueError) as exc:
                _log(f"Error reading activity timestamp ({exc}); re-initializing timestamp.")
                last_ts = touch_activity_file(activity_path)

            idle_seconds = max(0.0, time.time() - last_ts)
            decision = evaluate_watchdog_state(
                idle_seconds=idle_seconds,
                warning_sent=warning_sent,
                warning_threshold=warning_threshold,
                shutdown_threshold=shutdown_threshold,
            )

            if decision.action == "reset_warning":
                _log(
                    f"Activity resumed (idle={decision.idle_seconds}s < {warning_threshold}s); "
                    "resetting 25-minute warning state."
                )
                warning_sent = False

            elif decision.action == "warn_25m":
                _log(
                    f"Inactivity reached {decision.idle_seconds}s "
                    f"({decision.remaining_seconds}s remaining before auto-shutdown). Sending idle_warning_25m."
                )
                warn_payload: dict[str, object] = {
                    "event": "idle_warning_25m",
                    "idle_seconds": decision.idle_seconds,
                    "remaining_seconds": decision.remaining_seconds,
                }
                send_idle_signal(effective_backend_url, effective_secret, warn_payload)
                warning_sent = True

            elif decision.action == "shutdown_30m":
                _log(
                    f"Inactivity threshold reached ({decision.idle_seconds}s >= {shutdown_threshold}s). "
                    "Executing autosave, backend notification, llama-server teardown, and runtime.unassign()."
                )
                artifacts = AutosaveArtifacts(
                    saved_notebook_path=None,
                    saved_log_path="",
                    autosave_dir=str(autosave_dir),
                    notebook_count=0,
                )
                try:
                    artifacts = save_workspace_and_logs(
                        autosave_dir=autosave_dir,
                        workspace_dir=workspace_dir,
                        notebook_path=notebook_path,
                        llama_log_file=llama_log_file,
                        watchdog_log_file=log_file,
                    )
                except Exception as exc:
                    _log(f"30m autosave failed (continuing shutdown): {exc}")

                shutdown_payload: dict[str, object] = {
                    "event": "runtime_auto_closed",
                    "idle_seconds": decision.idle_seconds,
                    "remaining_seconds": 0,
                    "saved_notebook_path": artifacts.saved_notebook_path,
                    "saved_log_path": artifacts.saved_log_path or None,
                    "reason": "30-minute inactivity watchdog timeout",
                }
                try:
                    send_idle_signal(effective_backend_url, effective_secret, shutdown_payload)
                except Exception as exc:
                    _log(f"30m idle-signal delivery failed (continuing shutdown): {exc}")

                try:
                    stop_managed_llama_server(llama_pid_file)
                except Exception as exc:
                    _log(f"30m llama-server stop failed (continuing shutdown): {exc}")

                unassign_colab_runtime()
                return 0

            # Sleep in 1-second increments so SIGTERM exits promptly while preserving poll_interval
            slept = 0
            while slept < poll_interval and not stop_requested:
                step = min(1, poll_interval - slept)
                time.sleep(step)
                slept += step
    finally:
        if received_signum is not None:
            _log(f"Received signal {received_signum}; shutting down watchdog daemon cleanly.")
        current_recorded = read_pid_file(pid_path)
        if current_recorded == os.getpid():
            pid_path.unlink(missing_ok=True)

    return 0


def spawn_watchdog_daemon(
    activity_file: str | Path = DEFAULT_ACTIVITY_FILE,
    pid_file: str | Path = DEFAULT_PID_FILE,
    log_file: str | Path = DEFAULT_LOG_FILE,
    llama_pid_file: str | Path = DEFAULT_LLAMA_PID_FILE,
    llama_log_file: str | Path = DEFAULT_LLAMA_LOG_FILE,
    workspace_dir: str | Path = DEFAULT_WORKSPACE_DIR,
    autosave_dir: str | Path = DEFAULT_AUTOSAVE_DIR,
    notebook_path: str | Path | None = None,
    backend_url: str | None = None,
    watchdog_secret: str | None = None,
    watchdog_secret_env: str = DEFAULT_WATCHDOG_SECRET_ENV,
    poll_interval: int = POLL_INTERVAL_SECONDS,
    warning_threshold: int = WARNING_THRESHOLD_SECONDS,
    shutdown_threshold: int = SHUTDOWN_THRESHOLD_SECONDS,
    restart: bool = False,
) -> dict[str, object]:
    """Spawn this script as a detached background OS daemon (nohup equivalent, zero threads)."""
    pid_path = Path(pid_file)
    log_path = Path(log_file)
    existing_pid = read_pid_file(pid_path)

    if existing_pid is not None and is_pid_alive(existing_pid):
        if not restart:
            touch_activity_file(activity_file)
            return {
                "ok": True,
                "spawned": False,
                "already_running": True,
                "pid": existing_pid,
                "pid_file": str(pid_path),
                "activity_file": str(activity_file),
                "log_file": str(log_path),
            }
        _terminate_process_pid(
            existing_pid,
            grace_seconds=5.0,
            expected_cmdline_substr="watchdog_daemon",
        )
        pid_path.unlink(missing_ok=True)

    # Touch activity timestamp before launching daemon so countdown starts fresh at 30:00
    initial_ts = touch_activity_file(activity_file)

    secret_env_name = watchdog_secret_env.strip() if watchdog_secret_env else DEFAULT_WATCHDOG_SECRET_ENV
    effective_backend_url = resolve_backend_url(backend_url)
    effective_secret = resolve_watchdog_secret(
        explicit_secret=watchdog_secret,
        secret_env_var=secret_env_name,
    )

    cmd = [
        sys.executable,
        os.path.abspath(__file__),
        "--daemon",
        "--activity-file",
        str(activity_file),
        "--pid-file",
        str(pid_path),
        "--log-file",
        str(log_path),
        "--llama-pid-file",
        str(llama_pid_file),
        "--llama-log-file",
        str(llama_log_file),
        "--workspace-dir",
        str(workspace_dir),
        "--autosave-dir",
        str(autosave_dir),
        "--watchdog-secret-env",
        secret_env_name,
        "--poll-interval",
        str(poll_interval),
        "--warning-seconds",
        str(warning_threshold),
        "--shutdown-seconds",
        str(shutdown_threshold),
    ]
    if notebook_path:
        cmd.extend(["--notebook-path", str(notebook_path)])
    if effective_backend_url:
        cmd.extend(["--backend-url", effective_backend_url])

    # Pass secret via child environment instead of argv so it NEVER leaks in `ps aux`
    child_env = os.environ.copy()
    if effective_secret:
        child_env[secret_env_name] = effective_secret

    log_path.parent.mkdir(parents=True, exist_ok=True)
    popen_kwargs: dict[str, object] = {
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
        "env": child_env,
    }
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True
    else:
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
        )

    with log_path.open("ab") as log_fh:
        proc = subprocess.Popen(
            cmd,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            **popen_kwargs,
        )

    _write_text_atomic(pid_path, f"{proc.pid}\n")
    return {
        "ok": True,
        "spawned": True,
        "already_running": False,
        "pid": proc.pid,
        "pid_file": str(pid_path),
        "activity_file": str(activity_file),
        "log_file": str(log_path),
        "last_activity_ts": initial_ts,
    }


def stop_watchdog_daemon(pid_file: str | Path = DEFAULT_PID_FILE) -> dict[str, object]:
    """Terminate the running watchdog daemon OS process cleanly."""
    pid_path = Path(pid_file)
    pid = read_pid_file(pid_path)
    if pid is None:
        pid_path.unlink(missing_ok=True)
        return {"ok": True, "stopped": False, "pid": None, "message": "Watchdog daemon is not running."}

    stopped = _terminate_process_pid(
        pid,
        grace_seconds=5.0,
        expected_cmdline_substr="watchdog_daemon",
    )
    pid_path.unlink(missing_ok=True)
    return {
        "ok": stopped,
        "stopped": True,
        "pid": pid,
        "message": f"Watchdog daemon PID {pid} stopped." if stopped else f"Failed to stop PID {pid}.",
    }


def get_watchdog_status(
    activity_file: str | Path = DEFAULT_ACTIVITY_FILE,
    pid_file: str | Path = DEFAULT_PID_FILE,
    warning_threshold: int = WARNING_THRESHOLD_SECONDS,
    shutdown_threshold: int = SHUTDOWN_THRESHOLD_SECONDS,
) -> dict[str, object]:
    """Inspect live watchdog daemon PID and idle countdown metrics."""
    pid = read_pid_file(pid_file)
    alive = is_pid_alive(pid) if pid is not None else False
    last_ts: float | None = None
    idle_seconds: int | None = None
    remaining_seconds: int | None = None
    warning_active = False

    if Path(activity_file).exists():
        last_ts = read_last_activity_ts(activity_file, initialize_if_missing=False)
        idle_float = max(0.0, time.time() - last_ts)
        idle_seconds = int(idle_float)
        remaining_seconds = max(0, int(shutdown_threshold - idle_float))
        warning_active = idle_float >= warning_threshold

    return {
        "ok": True,
        "pid": pid,
        "running": alive,
        "activity_file": str(activity_file),
        "last_activity_ts": last_ts,
        "idle_seconds": idle_seconds,
        "remaining_seconds": remaining_seconds,
        "warning_active": warning_active,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Independent 30-minute Colab GPU protection watchdog OS daemon.",
        allow_abbrev=False,
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--spawn",
        action="store_true",
        help="Launch watchdog as a detached background OS daemon (nohup equivalent)",
    )
    mode.add_argument(
        "--daemon",
        action="store_true",
        help="Run the watchdog polling loop in the current OS process (invoked by --spawn)",
    )
    mode.add_argument(
        "--touch",
        action="store_true",
        help="Atomically update /tmp/agent_last_activity.ts with current Unix timestamp (heartbeat)",
    )
    mode.add_argument(
        "--stop",
        action="store_true",
        help="Stop the running watchdog OS daemon cleanly",
    )
    mode.add_argument(
        "--status",
        action="store_true",
        help="Report watchdog OS daemon liveness and current idle countdown",
    )

    parser.add_argument("--restart", action="store_true", help="With --spawn, restart if already running")
    parser.add_argument("--activity-file", default=DEFAULT_ACTIVITY_FILE)
    parser.add_argument("--pid-file", default=DEFAULT_PID_FILE)
    parser.add_argument("--log-file", default=DEFAULT_LOG_FILE)
    parser.add_argument("--llama-pid-file", default=DEFAULT_LLAMA_PID_FILE)
    parser.add_argument("--llama-log-file", default=DEFAULT_LLAMA_LOG_FILE)
    parser.add_argument("--workspace-dir", default=DEFAULT_WORKSPACE_DIR)
    parser.add_argument("--autosave-dir", default=DEFAULT_AUTOSAVE_DIR)
    parser.add_argument("--notebook-path", default=None)
    parser.add_argument(
        "--backend-url",
        default=None,
        help=(
            "Backend base URL for POST /runtime/idle-signal "
            "(defaults to COLAB_AGENT_BACKEND_URL or BACKEND_URL environment variable)"
        ),
    )
    parser.add_argument(
        "--watchdog-secret-env",
        default=DEFAULT_WATCHDOG_SECRET_ENV,
        help=(
            f"Environment variable name containing the shared secret sent in X-Watchdog-Secret "
            f"(default: {DEFAULT_WATCHDOG_SECRET_ENV}; never pass raw secrets on CLI argv)"
        ),
    )
    parser.add_argument("--poll-interval", type=int, default=POLL_INTERVAL_SECONDS)
    parser.add_argument("--warning-seconds", type=int, default=WARNING_THRESHOLD_SECONDS)
    parser.add_argument("--shutdown-seconds", type=int, default=SHUTDOWN_THRESHOLD_SECONDS)
    parser.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON output")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        if args.touch:
            ts = touch_activity_file(args.activity_file)
            out = {
                "ok": True,
                "activity_file": str(args.activity_file),
                "last_activity_ts": ts,
                "idle_seconds": 0,
                "remaining_seconds": args.shutdown_seconds,
            }
            if args.json_output:
                sys.stdout.write(json.dumps(out, indent=2) + "\n")
            else:
                print(f"{ts:.6f}")
            return 0

        if args.stop:
            out = stop_watchdog_daemon(pid_file=args.pid_file)
            if args.json_output:
                sys.stdout.write(json.dumps(out, indent=2) + "\n")
            else:
                print(out["message"])
            return 0 if out["ok"] else 1

        if args.status:
            out = get_watchdog_status(
                activity_file=args.activity_file,
                pid_file=args.pid_file,
                warning_threshold=args.warning_seconds,
                shutdown_threshold=args.shutdown_seconds,
            )
            if args.json_output:
                sys.stdout.write(json.dumps(out, indent=2) + "\n")
            else:
                print(
                    f"running={out['running']} pid={out['pid']} "
                    f"idle={out['idle_seconds']}s remaining={out['remaining_seconds']}s"
                )
            return 0

        if args.spawn:
            resolved_backend = resolve_backend_url(args.backend_url)
            resolved_secret = resolve_watchdog_secret(secret_env_var=args.watchdog_secret_env)
            out = spawn_watchdog_daemon(
                activity_file=args.activity_file,
                pid_file=args.pid_file,
                log_file=args.log_file,
                llama_pid_file=args.llama_pid_file,
                llama_log_file=args.llama_log_file,
                workspace_dir=args.workspace_dir,
                autosave_dir=args.autosave_dir,
                notebook_path=args.notebook_path,
                backend_url=resolved_backend,
                watchdog_secret=resolved_secret,
                watchdog_secret_env=args.watchdog_secret_env,
                poll_interval=args.poll_interval,
                warning_threshold=args.warning_seconds,
                shutdown_threshold=args.shutdown_seconds,
                restart=args.restart,
            )
            if args.json_output:
                sys.stdout.write(json.dumps(out, indent=2) + "\n")
            else:
                print(f"watchdog daemon pid={out['pid']} spawned={out['spawned']}")
            return 0

        # --daemon mode
        resolved_backend = resolve_backend_url(args.backend_url)
        resolved_secret = resolve_watchdog_secret(secret_env_var=args.watchdog_secret_env)
        return run_daemon_loop(
            activity_file=args.activity_file,
            pid_file=args.pid_file,
            log_file=args.log_file,
            llama_pid_file=args.llama_pid_file,
            llama_log_file=args.llama_log_file,
            workspace_dir=args.workspace_dir,
            autosave_dir=args.autosave_dir,
            notebook_path=args.notebook_path,
            backend_url=resolved_backend,
            watchdog_secret=resolved_secret,
            watchdog_secret_env=args.watchdog_secret_env,
            poll_interval=args.poll_interval,
            warning_threshold=args.warning_seconds,
            shutdown_threshold=args.shutdown_seconds,
        )
    except (
        ValueError,
        RuntimeError,
        OSError,
        TimeoutError,
        urllib.error.URLError,
        subprocess.SubprocessError,
    ) as exc:
        if args.json_output:
            sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}, indent=2) + "\n")
        else:
            _log(f"ERROR: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
