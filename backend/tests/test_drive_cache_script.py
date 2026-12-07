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
