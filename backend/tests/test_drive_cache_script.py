from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from runtime_scripts import drive_cache


def test_drive_cache_restore_resume_store_quota_and_cli_security(tmp_path: Path, monkeypatch) -> None:
    payload_bytes = b"GGUF" + (b"0123456789ABCDEF" * 64)
    total_len = len(payload_bytes)
    state: dict[str, Any] = {
        "folder_exists": True,
        "cached_file": {"id": "drv-f-1", "name": "test-model.gguf", "size": str(total_len)},
        "uploaded_chunks": bytearray(total_len),
        "uploaded_bytes": 0,
        "force_quota_error": False,
        "seen_ranges": [],
        "seen_upload_ranges": [],
    }

    class DriveTestHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/drive/v3/files":
                q = parse_qs(parsed.query).get("q", [""])[0]
                if "application/vnd.google-apps.folder" in q:
                    files = [{"id": "fld-1", "name": "Colab Agent IDE Models"}] if state["folder_exists"] else []
                else:
                    cf = state["cached_file"]
                    files = [cf] if cf else []
                body = json.dumps({"files": files}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path.startswith("/drive/v3/files/"):
                rng = self.headers.get("Range")
                state["seen_ranges"].append(rng)
                start = 0
                if rng and rng.startswith("bytes="):
                    start = int(rng.split("=", 1)[1].split("-", 1)[0])
                    chunk = payload_bytes[start:]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{total_len - 1}/{total_len}")
                else:
                    chunk = payload_bytes
                    self.send_response(200)
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                return

            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length) if length > 0 else b""

            if parsed.path == "/drive/v3/files":
                state["folder_exists"] = True
                body = json.dumps({"id": "fld-1", "name": "Colab Agent IDE Models"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/upload/drive/v3/files":
                if state["force_quota_error"]:
                    err = json.dumps({"error": {"errors": [{"reason": "storageQuotaExceeded"}]}}).encode("utf-8")
                    self.send_response(403)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return

                port = self.server.server_port
                self.send_response(200)
                self.send_header("Location", f"http://127.0.0.1:{port}/upload/session/abc")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            self.send_response(404)
            self.end_headers()

        def do_PUT(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            chunk = self.rfile.read(length) if length > 0 else b""
            cr = self.headers.get("Content-Range", "")
            state["seen_upload_ranges"].append(cr)
            # bytes start-end/total
            span = cr.replace("bytes ", "").split("/")[0]
            start_str, end_str = span.split("-")
            start, end = int(start_str), int(end_str)
            state["uploaded_chunks"][start : end + 1] = chunk
            state["uploaded_bytes"] = end + 1

            if end + 1 < total_len:
                self.send_response(308)
                self.send_header("Range", f"bytes=0-{end}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            done_body = json.dumps({"id": "drv-new-99", "name": "test-model.gguf", "size": str(total_len)}).encode("utf-8")
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(done_body)))
            self.end_headers()
            self.wfile.write(done_body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), DriveTestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(drive_cache, "TRUSTED_DRIVE_ORIGINS", (("http", "127.0.0.1"),))
    try:
        base_api = f"http://127.0.0.1:{server.server_port}/drive/v3"
        base_upload = f"http://127.0.0.1:{server.server_port}/upload/drive/v3"

        # 1) Restore with pre-existing .part triggers HTTP 206 Range resume
        models_dir = tmp_path / "models"
        models_dir.mkdir()
        part_file = models_dir / "test-model.gguf.part"
        part_file.write_bytes(payload_bytes[:100])

        res_restore = drive_cache.restore_model_from_drive(
            token="ya29.test",
            filename="test-model.gguf",
            dest_dir=str(models_dir),
            api_base=base_api,
            chunk_bytes=128,
        )
        assert res_restore["found"] is True
        assert res_restore["file_id"] == "drv-f-1"
        assert state["seen_ranges"] == ["bytes=100-"]
        assert (models_dir / "test-model.gguf").read_bytes() == payload_bytes
        assert not part_file.exists()

        # 2) Store chunked resumable upload (308 -> 201) when not yet cached
        state["cached_file"] = None
        state["folder_exists"] = False
        res_store = drive_cache.store_model_to_drive(
            token="ya29.test",
            filename="test-model.gguf",
            dest_dir=str(models_dir),
            api_base=base_api,
            upload_base=base_upload,
            chunk_bytes=256,
        )
        assert res_store["stored"] is True
        assert res_store["skipped"] is False
        assert res_store["file_id"] == "drv-new-99"
        assert len(state["seen_upload_ranges"]) > 1
        assert bytes(state["uploaded_chunks"]) == payload_bytes

        # 3) Store skips re-uploading when same filename + size already in folder
        state["cached_file"] = {"id": "drv-new-99", "name": "test-model.gguf", "size": str(total_len)}
        res_skip = drive_cache.store_model_to_drive(
            token="ya29.test",
            filename="test-model.gguf",
            dest_dir=str(models_dir),
            api_base=base_api,
            upload_base=base_upload,
        )
        assert res_skip["skipped"] is True

        # 4) 403 storageQuotaExceeded maps to DriveCacheError(exit_code=3)
        state["cached_file"] = None
        state["force_quota_error"] = True
        with pytest.raises(drive_cache.DriveCacheError) as exc_info:
            drive_cache.store_model_to_drive(
                token="ya29.test",
                filename="test-model.gguf",
                dest_dir=str(models_dir),
                api_base=base_api,
                upload_base=base_upload,
            )
        assert exc_info.value.exit_code == drive_cache.EXIT_QUOTA_EXCEEDED

        # 5) CLI strictly rejects --token on argv (env-only security) and forbids /content/drive
        with pytest.raises(SystemExit):
            drive_cache.main(["--mode", "restore", "--filename", "test-model.gguf", "--token", "leak"])
        with pytest.raises(drive_cache.DriveCacheError):
            drive_cache.validate_local_nvme_dest("/content/drive/MyDrive")
    finally:
        server.shutdown()
        server.server_close()


def test_drive_cache_strict_allowlist_and_runtime_script_hardening(tmp_path: Path) -> None:
    from runtime_scripts import download_model, start_llama_server, watchdog_daemon

    # 1) drive_cache strict https://www.googleapis.com allowlist rejects untrusted URLs
    for bad_url in (
        "http://www.googleapis.com/drive/v3",
        "https://evil.example.com/drive/v3",
        "https://169.254.169.254/latest/meta-data/",
        "https://user:pass@www.googleapis.com/drive/v3",
    ):
        with pytest.raises(drive_cache.DriveCacheError):
            drive_cache.validate_drive_url(bad_url)
    assert drive_cache.validate_drive_url("https://www.googleapis.com/drive/v3").startswith("https://")

    # 2) download_model blocks http:// downgrade and loopback/private IP redirects
    handler = download_model._AuthStrippingRedirectHandler()
    for bad_redirect in (
        "http://huggingface.co/model.gguf",
        "https://127.0.0.1/secret",
        "https://169.254.169.254/latest",
        "https://localhost/admin",
    ):
        with pytest.raises(Exception):
            handler.redirect_request(
                download_model.urllib.request.Request("https://huggingface.co/a"),
                None,
                302,
                "Found",
                {},
                bad_redirect,
            )

    # 3) start_llama_server --jinja flag when requested
    cmd = start_llama_server.build_llama_server_command(
        llama_bin="llama-server",
        model_path="/content/models/m.gguf",
        dynamic_ctx=8192,
        flash_attn_args=["--flash-attn", "on"],
        use_jinja=True,
    )
    assert "--jinja" in cmd
    assert "--flash-attn" in cmd and "on" in cmd

    # 4) watchdog_daemon clamps future timestamps and skips symlinks in save_workspace_and_logs
    ts_file = tmp_path / "agent_last_activity.ts"
    ts_file.write_text("9999999999.0\n", encoding="utf-8")
    clamped = watchdog_daemon.read_last_activity_ts(ts_file, initialize_if_missing=False)
    assert clamped < 9999999999.0

    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    (ws_dir / "real.ipynb").write_text('{"cells": []}', encoding="utf-8")
    outside = tmp_path / "secret.ipynb"
    outside.write_text('{"secret": true}', encoding="utf-8")
    symlink_nb = ws_dir / "link.ipynb"
    try:
        symlink_nb.symlink_to(outside)
    except OSError:
        pass  # Windows without Developer Mode may disallow symlink creation

    artifacts = watchdog_daemon.save_workspace_and_logs(
        autosave_dir=tmp_path / "autosave",
        workspace_dir=ws_dir,
        llama_log_file=tmp_path / "missing_llama.log",
        watchdog_log_file=tmp_path / "missing_wd.log",
    )
    assert artifacts.notebook_count == 1


def test_drive_cache_308_no_redirect_incomplete_upload_ports_and_normpath(tmp_path: Path, monkeypatch) -> None:
    import urllib.error
    import urllib.request

    # 1) http_error_308 returns None for PUT / Content-Range even if Location header is present
    handler = drive_cache._DriveAuthStrippingRedirectHandler()
    put_req = urllib.request.Request(
        "https://www.googleapis.com/upload/drive/v3/files",
        data=b"abc",
        headers={"Content-Range": "bytes 0-2/10"},
        method="PUT",
    )
    assert handler.http_error_308(put_req, None, 308, "Resume Incomplete", {"Location": "https://evil.example.com"}) is None

    # 2) GET media download allows auth-stripped HTTPS *.googleusercontent.com redirect, blocks HTTP/non-GET
    get_req = urllib.request.Request(
        "https://www.googleapis.com/drive/v3/files/fid1?alt=media",
        headers={"Authorization": "Bearer secret-tok"},
        method="GET",
    )
    redir_req = handler.redirect_request(
        get_req,
        None,
        302,
        "Found",
        {},
        "https://doc-00-11-docs.googleusercontent.com/download?id=1",
    )
    assert redir_req is not None
    assert "Authorization" not in redir_req.headers
    assert "Authorization" not in redir_req.unredirected_hdrs

    with pytest.raises(urllib.error.URLError):
        handler.redirect_request(
            get_req,
            None,
            302,
            "Found",
            {},
            "http://doc-00-11-docs.googleusercontent.com/download?id=1",
        )
    with pytest.raises(urllib.error.URLError):
        handler.redirect_request(
            put_req,
            None,
            302,
            "Found",
            {},
            "https://doc-00-11-docs.googleusercontent.com/download?id=1",
        )

    # 3) Port validation and posixpath.normpath in validate_local_nvme_dest
    assert drive_cache.is_trusted_drive_url("https://www.googleapis.com:443/drive/v3") is True
    assert drive_cache.is_trusted_drive_url("https://www.googleapis.com:8443/drive/v3") is False
    assert drive_cache.is_trusted_drive_url("https://www.googleapis.com:99999/drive/v3") is False
    with pytest.raises(drive_cache.DriveCacheError):
        drive_cache.validate_local_nvme_dest("/content/models/../drive/MyDrive")

    # 4) store_model_to_drive fails if final 200/201 lacks file_id or offset != total_size
    payload = b"GGUF" + b"A" * 60

    class IncompleteDriveHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            q = parse_qs(parsed.query).get("q", [""])[0]
            if "application/vnd.google-apps.folder" in q:
                body = json.dumps({"files": [{"id": "fld-1", "name": "Colab Agent IDE Models"}]}).encode("utf-8")
            else:
                body = json.dumps({"files": []}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            port = self.server.server_port
            self.send_response(200)
            self.send_header("Location", f"http://127.0.0.1:{port}/upload/session/incomplete")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_PUT(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            # Return 200 with empty JSON (missing id)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), IncompleteDriveHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    monkeypatch.setattr(drive_cache, "TRUSTED_DRIVE_ORIGINS", (("http", "127.0.0.1"),))
    try:
        models_dir = tmp_path / "inc_models"
        models_dir.mkdir()
        (models_dir / "inc.gguf").write_bytes(payload)
        with pytest.raises(drive_cache.DriveCacheError) as exc_info:
            drive_cache.store_model_to_drive(
                token="ya29.test",
                filename="inc.gguf",
                dest_dir=str(models_dir),
                api_base=f"http://127.0.0.1:{srv.server_port}/drive/v3",
                upload_base=f"http://127.0.0.1:{srv.server_port}/upload/drive/v3",
            )
        assert exc_info.value.code == "incomplete_upload"
    finally:
        srv.shutdown()
        srv.server_close()


def test_start_llama_server_so_symlinks_ld_library_path_and_release_opener(tmp_path: Path, monkeypatch) -> None:
    import io
    import os
    import tarfile
    import urllib.error
    import urllib.request
    from runtime_scripts import start_llama_server

    # 1) Release archive extraction materializes safe .so SONAME symlinks and skips traversal symlinks
    archive_path = tmp_path / "release.tar.gz"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    with tarfile.open(archive_path, "w:gz") as tar:
        for name, data in (("build/bin/llama-server", b"#!/bin/sh\necho ok\n"), ("build/bin/libllama.so.0.0.1", b"ELF")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        safe_sym = tarfile.TarInfo("build/bin/libllama.so.0")
        safe_sym.type = tarfile.SYMTYPE
        safe_sym.linkname = "libllama.so.0.0.1"
        tar.addfile(safe_sym)

        chain_sym = tarfile.TarInfo("build/bin/libllama.so")
        chain_sym.type = tarfile.SYMTYPE
        chain_sym.linkname = "libllama.so.0"
        tar.addfile(chain_sym)

        bad_sym = tarfile.TarInfo("build/bin/libevil.so")
        bad_sym.type = tarfile.SYMTYPE
        bad_sym.linkname = "../../../etc/passwd"
        tar.addfile(bad_sym)

    start_llama_server._extract_release_archive(archive_path, bin_dir)
    assert (bin_dir / "llama-server").is_file()
    assert (bin_dir / "libllama.so.0.0.1").is_file()
    assert (bin_dir / "libllama.so.0").is_symlink() or (bin_dir / "libllama.so.0").is_file()
    assert (bin_dir / "libllama.so").is_symlink() or (bin_dir / "libllama.so").is_file()
    assert not (bin_dir / "libevil.so").exists()

    # 2) LD_LIBRARY_PATH prepended in detect_flash_attn_args
    seen_envs: list[str] = []

    def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
        seen_envs.append(kwargs["env"].get("LD_LIBRARY_PATH", ""))

        class Proc:
            stdout = "--flash-attn [on|off]"
            stderr = ""

        return Proc()

    monkeypatch.setattr(start_llama_server.subprocess, "run", fake_run)
    args = start_llama_server.detect_flash_attn_args(str(bin_dir / "llama-server"))
    assert args == ["--flash-attn", "on"]
    assert seen_envs[0].split(os.pathsep)[0] == str(bin_dir)

    # 3) Release redirect handler rejects untrusted targets
    r_handler = start_llama_server._ReleaseRedirectHandler()
    with pytest.raises(urllib.error.URLError):
        r_handler.redirect_request(
            urllib.request.Request("https://github.com/ggml-org/llama.cpp/releases"),
            None,
            302,
            "Found",
            {},
            "https://evil.example.com/llama.tar.gz",
        )


def test_watchdog_30m_isolation_50mib_cap_and_https_no_redirect(tmp_path: Path, monkeypatch) -> None:
    from runtime_scripts import watchdog_daemon

    # 1) 30m shutdown ALWAYS calls unassign_colab_runtime() even if autosave, signal, and llama stop raise
    act_file = tmp_path / "activity.ts"
    act_file.write_text("1.0\n", encoding="utf-8")
    pid_file = tmp_path / "wd.pid"
    unassigned = {"called": False}

    monkeypatch.setattr(watchdog_daemon, "save_workspace_and_logs", lambda **kw: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(watchdog_daemon, "send_idle_signal", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("net fail")))
    monkeypatch.setattr(watchdog_daemon, "stop_managed_llama_server", lambda *a, **kw: (_ for _ in ()).throw(OSError("kill fail")))
    monkeypatch.setattr(watchdog_daemon, "unassign_colab_runtime", lambda: unassigned.__setitem__("called", True) or True)

    rc = watchdog_daemon.run_daemon_loop(
        activity_file=act_file,
        pid_file=pid_file,
        log_file=tmp_path / "wd.log",
        llama_pid_file=tmp_path / "llama.pid",
        llama_log_file=tmp_path / "llama.log",
        workspace_dir=tmp_path / "ws",
        autosave_dir=tmp_path / "as",
        warning_threshold=10,
        shutdown_threshold=20,
        poll_interval=1,
    )
    assert rc == 0
    assert unassigned["called"] is True
    monkeypatch.undo()

    # 2) save_workspace_and_logs caps tar archive at 50 MiB
    ws_big = tmp_path / "ws_big"
    ws_big.mkdir()
    (ws_big / "small.py").write_text("print(1)\n", encoding="utf-8")
    big_file = ws_big / "huge_weights.bin"
    with big_file.open("wb") as fh:
        fh.seek(55 * 1024 * 1024)
        fh.write(b"\x00")
    art = watchdog_daemon.save_workspace_and_logs(
        autosave_dir=tmp_path / "autosave_big",
        workspace_dir=ws_big,
        llama_log_file=tmp_path / "no_llama.log",
        watchdog_log_file=tmp_path / "no_wd.log",
    )
    archive = Path(art.autosave_dir) / "workspace_snapshot.tar.gz"
    assert archive.is_file()
    assert archive.stat().st_size <= 50 * 1024 * 1024

    # 3) send_idle_signal refuses non-HTTPS non-loopback URL and blocks redirects
    assert (
        watchdog_daemon.send_idle_signal(
            "http://remote-backend.example.com",
            "wd-sec",
            {"event": "idle_warning_25m", "idle_seconds": 1500, "remaining_seconds": 300},
        )
        is False
    )

    class RedirectHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:9/steal")
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.setattr(watchdog_daemon, "_is_running_on_colab", lambda: False)
        ok = watchdog_daemon.send_idle_signal(
            f"http://127.0.0.1:{srv.server_port}",
            "wd-sec",
            {"event": "idle_warning_25m", "idle_seconds": 1500, "remaining_seconds": 300},
        )
        assert ok is False
    finally:
        srv.shutdown()
        srv.server_close()


def test_download_model_fails_closed_on_gaierror_port_non_global_and_initial_url(monkeypatch) -> None:
    import socket
    import urllib.error
    from runtime_scripts import download_model

    # Non-global CGNAT 100.64.0.1 and IPv4-mapped loopback ::ffff:127.0.0.1 rejected
    for bad_url in (
        "https://100.64.0.1/model.gguf",
        "https://[::ffff:127.0.0.1]/model.gguf",
        "https://huggingface.co:99999/model.gguf",
        "https://huggingface.co:0/model.gguf",
    ):
        with pytest.raises(urllib.error.URLError):
            download_model._validate_safe_https_url(bad_url)

    # socket.gaierror fails closed
    monkeypatch.setattr(
        download_model.socket,
        "getaddrinfo",
        lambda *a, **kw: (_ for _ in ()).throw(socket.gaierror("DNS error")),
    )
    with pytest.raises(urllib.error.URLError):
        download_model._validate_safe_https_url("https://nonexistent.invalid/model.gguf")

    # probe_remote_metadata and _download_via_http_stream validate initial URL before network I/O
    with pytest.raises(urllib.error.URLError):
        download_model.probe_remote_metadata("http://127.0.0.1/model.gguf")
    with pytest.raises(urllib.error.URLError):
        download_model._download_via_http_stream(
            url="https://100.64.0.1/model.gguf",
            final_path=Path("/tmp/m.gguf"),
            expected_size=None,
            hf_token=None,
            force=False,
        )


def test_start_llama_server_oom_and_flash_attn_retry_env_and_json_error_logging(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    import os
    from runtime_scripts import start_llama_server

    model_file = tmp_path / "model.gguf"
    model_file.write_bytes(b"GGUF" + b"\x00" * 4096)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    llama_bin = bin_dir / "llama-server"
    llama_bin.write_bytes(b"#!/bin/sh\necho ok\n")

    # 1) _build_llama_subprocess_env prepends bin_dir, deduplicates, and only adds existing CUDA dirs
    cuda_compat = tmp_path / "cuda_compat"
    cuda_compat.mkdir()
    monkeypatch.setenv("LD_LIBRARY_PATH", f"/existing/lib{os.pathsep}{bin_dir}{os.pathsep}/existing/lib")
    orig_isdir = start_llama_server.os.path.isdir
    monkeypatch.setattr(
        start_llama_server.os.path,
        "isdir",
        lambda p: (p == "/usr/local/cuda/compat") or (False if p == "/usr/local/cuda/lib64" else orig_isdir(p)),
    )
    env = start_llama_server._build_llama_subprocess_env(str(llama_bin))
    ld_parts = env["LD_LIBRARY_PATH"].split(os.pathsep)
    assert ld_parts[0] == str(bin_dir)
    assert "/usr/local/cuda/compat" in ld_parts
    assert "/usr/local/cuda/lib64" not in ld_parts
    assert len(ld_parts) == len(set(ld_parts))

    # 2) OOM retry halves dynamic_ctx (16384 -> 8192) and succeeds on retry
    gpu_info = start_llama_server.GpuMemoryInfo(
        name="Tesla T4",
        memory_total_mb=15360,
        memory_free_mb=14900,
        vram_total_gb=15.0,
        vram_free_gb=14.551,
        vram_used_gb=0.449,
    )
    monkeypatch.setattr(start_llama_server, "query_gpu_memory", lambda gpu_index=0: gpu_info)
    monkeypatch.setattr(start_llama_server, "ensure_llama_server_binary", lambda explicit=None: str(llama_bin))
    monkeypatch.setattr(start_llama_server, "detect_flash_attn_args", lambda _b: ["--flash-attn", "on"])
    monkeypatch.setattr(start_llama_server, "stop_llama_server", lambda pid_file, grace_seconds=5.0: {"ok": True})

    seen_cmds: list[list[str]] = []

    class FakeProc:
        def __init__(self, pid: int, exit_code: int | None) -> None:
            self.pid = pid
            self._exit_code = exit_code

        def poll(self) -> int | None:
            return self._exit_code

    def fake_popen_oom(cmd, stdout=None, **_kwargs):  # type: ignore[no-untyped-def]
        seen_cmds.append(list(cmd))
        if len(seen_cmds) == 1:
            stdout.write(b"ggml_cuda_init: CUDA error: out of memory\n")
            stdout.flush()
            return FakeProc(101, 1)
        return FakeProc(102, None)

    monkeypatch.setattr(start_llama_server.subprocess, "Popen", fake_popen_oom)
    monkeypatch.setattr(start_llama_server, "check_health_once", lambda _url: (True, 200, '{"status":"ok"}'))

    res = start_llama_server.start_llama_server(
        model_path=model_file,
        requested_ctx=16384,
        pid_file=tmp_path / "llama.pid",
        log_file=tmp_path / "llama.log",
        health_timeout_seconds=10.0,
    )
    assert res.ok is True
    assert res.dynamic_ctx == 8192
    assert len(seen_cmds) == 2
    assert seen_cmds[0][seen_cmds[0].index("-c") + 1] == "16384"
    assert seen_cmds[1][seen_cmds[1].index("-c") + 1] == "8192"

    # 3) Flash-attention flag error retries without --flash-attn and succeeds
    seen_cmds.clear()

    def fake_popen_fa(cmd, stdout=None, **_kwargs):  # type: ignore[no-untyped-def]
        seen_cmds.append(list(cmd))
        if len(seen_cmds) == 1:
            stdout.write(b"error: invalid argument: --flash-attn\n")
            stdout.flush()
            return FakeProc(201, 1)
        return FakeProc(202, None)

    monkeypatch.setattr(start_llama_server.subprocess, "Popen", fake_popen_fa)
    res_fa = start_llama_server.start_llama_server(
        model_path=model_file,
        requested_ctx=4096,
        pid_file=tmp_path / "llama_fa.pid",
        log_file=tmp_path / "llama_fa.log",
        health_timeout_seconds=10.0,
    )
    assert res_fa.ok is True
    assert len(seen_cmds) == 2
    assert "--flash-attn" in seen_cmds[0]
    assert "--flash-attn" not in seen_cmds[1]

    # 4) main(--json) ALWAYS logs ERROR to stderr AND emits JSON error to stdout
    capsys.readouterr()
    monkeypatch.setattr(
        start_llama_server,
        "start_llama_server",
        lambda **_kw: (_ for _ in ()).throw(RuntimeError("fatal crash\n--- log tail ---\nlibcudart missing")),
    )
    rc = start_llama_server.main(["--model-path", str(model_file), "--json"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "ERROR: fatal crash" in captured.err
    parsed_out = json.loads(captured.out)
    assert parsed_out["ok"] is False
    assert "libcudart missing" in parsed_out["error"]


def test_start_llama_server_does_not_falsely_retry_flash_attn_on_early_non_fa_errors(
    tmp_path: Path, monkeypatch
) -> None:
    from runtime_scripts import start_llama_server

    model_file = tmp_path / "error-named-model.gguf"
    model_file.write_bytes(b"GGUF" + b"\x00" * 4096)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    llama_bin = bin_dir / "llama-server"
    llama_bin.write_bytes(b"#!/bin/sh\necho ok\n")

    gpu_info = start_llama_server.GpuMemoryInfo(
        name="Tesla T4",
        memory_total_mb=15360,
        memory_free_mb=14900,
        vram_total_gb=15.0,
        vram_free_gb=14.551,
        vram_used_gb=0.449,
    )
    monkeypatch.setattr(start_llama_server, "query_gpu_memory", lambda gpu_index=0: gpu_info)
    monkeypatch.setattr(start_llama_server, "ensure_llama_server_binary", lambda explicit=None: str(llama_bin))
    monkeypatch.setattr(start_llama_server, "detect_flash_attn_args", lambda _b: ["--flash-attn", "on"])
    monkeypatch.setattr(start_llama_server, "stop_llama_server", lambda pid_file, grace_seconds=5.0: {"ok": True})

    class FakeProc:
        def __init__(self, pid: int, exit_code: int | None) -> None:
            self.pid = pid
            self._exit_code = exit_code

        def poll(self) -> int | None:
            return self._exit_code

    early_errors = (
        b"error while loading shared libraries: libcudart.so.12: cannot open shared object file\n",
        b"llama_model_load: error loading model: invalid GGUF magic\n",
        b"error: invalid argument: --jinja\n",
        b"ggml_cuda_init: CUDA error: out of memory\n",
        b"llama_context: flash_attn = 1\nerror: failed to initialize backend\n",
    )

    for idx, err_bytes in enumerate(early_errors):
        seen_cmds: list[list[str]] = []
        log_path = tmp_path / f"early_{idx}.log"
        # Pre-seed log with an old flash-attn error from an earlier session to verify offset isolation
        log_path.write_text("error: invalid argument: --flash-attn\n", encoding="utf-8")

        def fake_popen(cmd, stdout=None, _err=err_bytes, _cmds=seen_cmds, **_kwargs):  # type: ignore[no-untyped-def]
            _cmds.append(list(cmd))
            stdout.write(_err)
            stdout.flush()
            return FakeProc(300 + len(_cmds), 1)

        monkeypatch.setattr(start_llama_server.subprocess, "Popen", fake_popen)
        with pytest.raises(RuntimeError) as exc_info:
            start_llama_server.start_llama_server(
                model_path=model_file,
                requested_ctx=start_llama_server.MIN_CONTEXT_LENGTH,
                pid_file=tmp_path / f"early_{idx}.pid",
                log_file=log_path,
                health_timeout_seconds=10.0,
            )
        assert len(seen_cmds) == 1
        assert "--flash-attn" in seen_cmds[0]
        assert "CMD:" not in str(exc_info.value)
        assert _err_line(err_bytes) in str(exc_info.value)


def _err_line(raw: bytes) -> str:
    return raw.decode("utf-8").splitlines()[0]
