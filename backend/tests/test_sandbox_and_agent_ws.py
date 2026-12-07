from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel
from starlette.websockets import WebSocketDisconnect

from app.config import Settings, get_settings
from app.main import create_app
from app.routers.ws import get_agent_engine
from app.schemas.auth import UserProfile
from app.schemas.ws import (
    ToolApprovalRequestEvent,
    ToolApprovalResponseEvent,
    UserPromptEvent,
)
from app.services.agent_engine import AgentEngine, ThinkingStreamParser
from app.services.colab_bridge import ColabBridge, ColabExecutionResult, get_colab_bridge
from app.services.sandbox import (
    SandboxViolationError,
    canonicalize_colab_path,
    code_mutates_drive,
    evaluate_path_access,
)
from app.services.session_store import SessionData, SessionStore, get_session_store
from app.services.ws_manager import WebSocketManager, get_ws_manager


def test_sandbox_blocks_path_traversal_and_enforces_drive_protection() -> None:
    assert canonicalize_colab_path("/content/workspace/src/train.py") == (
        "/content/workspace/src/train.py"
    )
    assert canonicalize_colab_path("relative/model.py") == "/content/workspace/relative/model.py"

    forbidden_paths = [
        "/content/workspace/../etc/passwd",
        "../../etc/shadow",
        "/content/workspace/%2e%2e/etc/passwd",
        "/content/workspace/%252e%252e/secret.txt",
        "/content/workspace_evil/pwn.py",
        "/content/drive_evil/file.txt",
        "/etc/passwd",
        "/tmp/outside.py",
        "/content/workspace/bad\x00name.py",
        "/content/workspace\\..\\etc\\passwd",
    ]
    for bad in forbidden_paths:
        with pytest.raises(SandboxViolationError):
            evaluate_path_access(bad, "write", "autonomous")

    # Workspace write in autonomous mode needs no approval; in approved mode it does
    ws_auto = evaluate_path_access("/content/workspace/main.py", "write", "autonomous")
    assert ws_auto.requires_approval is False
    assert ws_auto.requires_drive_protection is False

    ws_approved = evaluate_path_access("/content/workspace/main.py", "write", "approved")
    assert ws_approved.requires_approval is True

    # /content/drive write/modify/delete MUST ALWAYS require approval even in autonomous mode
    for op in ("write", "modify", "delete"):
        decision = evaluate_path_access("/content/drive/MyDrive/dataset.csv", op, "autonomous")
        assert decision.requires_drive_protection is True
        assert decision.requires_approval is True
        assert decision.risk_level == "critical"

    assert code_mutates_drive("open('/content/drive/MyDrive/out.txt', 'w').write('x')") is True
    assert code_mutates_drive("print('hello from /content/workspace')") is False


def test_thinking_stream_parser_handles_split_tag_boundaries() -> None:
    parser = ThinkingStreamParser()
    chunks = ["Hello ", "<t", "hin", "k>step ", "1\nstep 2", "</t", "hink>", " Final answer!"]

    collected = []
    for chunk in chunks:
        collected.extend(parser.feed(chunk))
    collected.extend(parser.flush())

    kinds = [tok.kind for tok in collected]
    assert "thinking_start" in kinds
    assert "thinking_end" in kinds
    assert kinds.index("thinking_start") < kinds.index("thinking_end")

    thought_text = "".join(tok.text for tok in collected if tok.kind == "thinking_chunk")
    visible_text = "".join(tok.text for tok in collected if tok.kind == "text")
    assert thought_text == "step 1\nstep 2"
    assert visible_text == "Hello  Final answer!"


def _sse_stream_bytes(chunks: list[dict[str, Any]]) -> bytes:
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


@pytest.mark.asyncio
async def test_agent_engine_streaming_thinking_and_drive_approval_gate() -> None:
    settings = Settings(
        llama_server_base_url="http://127.0.0.1:8080",
        max_autonomous_turns=10,
        cell_execution_timeout_seconds=300,
    )
    turn_counter = {"n": 0}

    def llama_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://127.0.0.1:8080/v1/chat/completions"
        turn_counter["n"] += 1
        if turn_counter["n"] == 1:
            sse = _sse_stream_bytes(
                [
                    {"choices": [{"delta": {"content": "<thi"}}]},
                    {"choices": [{"delta": {"content": "nk>Inspecting drive target</th"}}]},
                    {"choices": [{"delta": {"content": "ink>"}}]},
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_drive_1",
                                            "type": "function",
                                            "function": {
                                                "name": "write_workspace_file",
                                                "arguments": json.dumps(
                                                    {
                                                        "path": "/content/drive/MyDrive/report.txt",
                                                        "content": "hello",
                                                    }
                                                ),
                                            },
                                        }
                                    ]
                                }
                            }
                        ]
                    },
                ]
            )
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)

        sse2 = _sse_stream_bytes(
            [
                {"choices": [{"delta": {"content": "Understood, Drive write was cancelled."}}]},
            ]
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse2)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(llama_handler))

    class RecordingBridge(ColabBridge):
        def __init__(self) -> None:
            super().__init__(settings=settings)
            self.write_executed = False

        async def execute_code(self, **kwargs: Any) -> ColabExecutionResult:
            code = kwargs.get("code", "")
            if "open(_target, 'w'" in code:
                self.write_executed = True
            return ColabExecutionResult(status="ok", stdout="", stderr="", exit_code=0)

    bridge = RecordingBridge()
    engine = AgentEngine(settings=settings, colab_bridge=bridge, http_client=http_client)
    session = SessionData(
        session_id="sid-1",
        user=UserProfile(id="u1", email="u1@example.com", name="User"),
        access_token="token",
        runtime_session_id="rt-1",
        runtime_state="running",
    )

    emitted: list[BaseModel] = []
    approval_requests: list[ToolApprovalRequestEvent] = []

    async def emit(ev: BaseModel) -> None:
        emitted.append(ev)

    async def deny_approval(req: ToolApprovalRequestEvent) -> ToolApprovalResponseEvent:
        approval_requests.append(req)
        return ToolApprovalResponseEvent(
            request_id=req.request_id,
            approved=False,
            reason="Do not touch Drive",
        )

    await engine.run_prompt(
        session=session,
        prompt_event=UserPromptEvent(
            prompt="Write report to Drive",
            model_id="deepseek-r1-distill-qwen-7b-q4_k_m",
            thinking_mode=True,
            autonomy_mode="autonomous",
        ),
        emit=emit,
        request_approval=deny_approval,
    )

    event_types = [getattr(e, "type", "") for e in emitted]
    assert "thinking_start" in event_types
    assert "thinking_chunk" in event_types
    assert "thinking_end" in event_types
    assert event_types[-1] == "assistant_message"

    # Even in autonomous mode, Drive write triggered mandatory critical approval
    assert len(approval_requests) == 1
    assert approval_requests[0].requires_drive_protection is True
    assert approval_requests[0].risk_level == "critical"
    assert bridge.write_executed is False


@pytest.mark.asyncio
async def test_agent_enforces_10_turn_limit_and_cell_timeout() -> None:
    settings = Settings(
        llama_server_base_url="http://127.0.0.1:8080",
        max_autonomous_turns=10,
        cell_execution_timeout_seconds=1,
    )
    assert Settings().max_autonomous_turns == 10
    assert Settings().cell_execution_timeout_seconds == 300

    def infinite_tool_handler(request: httpx.Request) -> httpx.Response:
        sse = _sse_stream_bytes(
            [
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_loop",
                                        "type": "function",
                                        "function": {
                                            "name": "execute_python_cell",
                                            "arguments": json.dumps(
                                                {"code": "print('ping')", "cell_index": 0}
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

    class FastBridge(ColabBridge):
        def __init__(self) -> None:
            super().__init__(settings=settings)
            self.calls = 0

        async def execute_code(self, **kwargs: Any) -> ColabExecutionResult:
            self.calls += 1
            return ColabExecutionResult(status="ok", stdout="ping\n", exit_code=0, duration_ms=5)

    bridge = FastBridge()
    engine = AgentEngine(
        settings=settings,
        colab_bridge=bridge,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(infinite_tool_handler)),
    )
    session = SessionData(
        session_id="sid-loop",
        user=UserProfile(id="u", email="u@example.com", name="User"),
        access_token="tok",
        runtime_session_id="rt-loop",
        runtime_state="running",
    )

    emitted: list[BaseModel] = []

    async def emit(ev: BaseModel) -> None:
        emitted.append(ev)

    async def approve(req: ToolApprovalRequestEvent) -> ToolApprovalResponseEvent:
        return ToolApprovalResponseEvent(request_id=req.request_id, approved=True)

    await engine.run_prompt(
        session=session,
        prompt_event=UserPromptEvent(
            prompt="Run loop",
            model_id="qwen2.5-coder-7b-q4_k_m",
            thinking_mode=False,
            autonomy_mode="autonomous",
        ),
        emit=emit,
        request_approval=approve,
    )

    assert bridge.calls == 10
    assert any(getattr(e, "code", None) == "max_turns_reached" for e in emitted)

    # Cell timeout test
    timeout_settings = Settings(
        llama_server_base_url="http://127.0.0.1:8080",
        max_autonomous_turns=1,
        cell_execution_timeout_seconds=1,
    )

    class SlowBridge(ColabBridge):
        def __init__(self) -> None:
            super().__init__(settings=timeout_settings)

        async def execute_code(self, **kwargs: Any) -> ColabExecutionResult:
            await asyncio.sleep(5)
            return ColabExecutionResult(status="ok", stdout="late", exit_code=0)

    timeout_engine = AgentEngine(
        settings=timeout_settings,
        colab_bridge=SlowBridge(),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(infinite_tool_handler)),
    )
    timeout_events: list[BaseModel] = []

    async def emit_timeout(ev: BaseModel) -> None:
        timeout_events.append(ev)

    await timeout_engine.run_prompt(
        session=session,
        prompt_event=UserPromptEvent(
            prompt="Run slow cell",
            model_id="qwen2.5-coder-7b-q4_k_m",
            thinking_mode=False,
            autonomy_mode="autonomous",
        ),
        emit=emit_timeout,
        request_approval=approve,
    )
    cell_results = [e for e in timeout_events if getattr(e, "type", "") == "cell_execution_result"]
    assert len(cell_results) == 1
    assert getattr(cell_results[0], "timed_out") is True
    assert getattr(cell_results[0], "status") == "timeout"


def test_websocket_rejects_sid_query_and_unauthenticated_connections() -> None:
    settings = Settings(
        frontend_origin="http://localhost:3000",
        allowed_origins="http://localhost:3000",
    )
    store = SessionStore()
    ws_manager = WebSocketManager()
    session = store.create_session(
        user=UserProfile(id="u-ws", email="ws@example.com", name="WS User"),
        access_token="tok-ws",
    )

    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store
    app.dependency_overrides[get_ws_manager] = lambda: ws_manager
    app.dependency_overrides[get_colab_bridge] = lambda: ColabBridge(settings=settings)
    app.dependency_overrides[get_agent_engine] = lambda: AgentEngine(settings=settings)

    client = TestClient(app)

    # Unauthenticated WS rejected with 4401
    with pytest.raises(WebSocketDisconnect) as unauth_exc:
        with client.websocket_connect("/ws/agent"):
            pass
    assert unauth_exc.value.code == 4401

    # Passing ?sid= in query string rejected with 4400 even with valid cookie
    client.cookies.set("colab_agent_sid", session.session_id)
    with pytest.raises(WebSocketDisconnect) as sid_exc:
        with client.websocket_connect(f"/ws/agent?sid={session.session_id}"):
            pass
    assert sid_exc.value.code == 4400

    # Valid cookie connects cleanly and processes heartbeat
    with client.websocket_connect("/ws/agent") as ws:
        ws.send_json({"type": "heartbeat", "source": "user"})
        reply = ws.receive_json()
        assert reply["type"] == "runtime_metrics"
        assert reply["remaining_seconds"] == 1800

        # Malformed JSON frame emits recoverable WsErrorEvent instead of crashing WS loop
        ws.send_text("{not-valid-json")
        err_reply = ws.receive_json()
        assert err_reply["type"] == "error"
        assert err_reply["code"] == "invalid_ws_payload"
        assert err_reply["recoverable"] is True

        # Revoking session causes next frame to close WS with 4401
        store.delete_session(session.session_id)
        ws.send_json({"type": "heartbeat", "source": "user"})
        with pytest.raises(WebSocketDisconnect) as expired_exc:
            ws.receive_json()
        assert expired_exc.value.code == 4401


@pytest.mark.asyncio
async def test_ws_manager_close_session_connections_and_agent_edge_cases() -> None:
    # 1) ThinkingStreamParser: non-thinking mode preserves <think> literal, reasoning guard works
    parser_off = ThinkingStreamParser()
    assert parser_off.in_thinking is False
    parser_in = ThinkingStreamParser()
    t1 = parser_in.feed("<think>abc")
    assert parser_in.in_thinking is True
    t2 = parser_in.feed_reasoning_field("more")
    assert [t.kind for t in t2] == ["thinking_chunk"]
    assert t1[0].kind == "thinking_start"

    # 2) Relay fallback on ConnectError + error guarantees final AssistantMessageEvent(done=True)
    settings = Settings(
        llama_server_base_url="http://127.0.0.1:19999",
        max_autonomous_turns=5,
        cell_execution_timeout_seconds=10,
    )

    def mcp_relay_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://colaboratory.googleapis.com/mcp":
            body = json.loads(request.content.decode("utf-8"))
            if body["params"]["name"] == "execute_code":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "stdout": json.dumps(
                                {
                                    "ok": True,
                                    "data": {
                                        "choices": [
                                            {
                                                "message": {
                                                    "content": "<think>literal tag</think> Relayed OK",
                                                }
                                            }
                                        ]
                                    },
                                }
                            ),
                            "stderr": "",
                            "exit_code": 0,
                        },
                    },
                )
        return httpx.Response(404)

    def connect_error_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused")

    bridge = ColabBridge(
        settings=settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(mcp_relay_handler)),
    )
    engine = AgentEngine(
        settings=settings,
        colab_bridge=bridge,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(connect_error_handler)),
    )
    session = SessionData(
        session_id="sid-relay",
        user=UserProfile(id="u-r", email="r@example.com", name="Relay"),
        access_token="tok",
        runtime_session_id="rt-relay",
        runtime_state="running",
    )
    emitted: list[BaseModel] = []

    async def emit(ev: BaseModel) -> None:
        emitted.append(ev)

    async def approve(req: ToolApprovalRequestEvent) -> ToolApprovalResponseEvent:
        return ToolApprovalResponseEvent(request_id=req.request_id, approved=True)

    await engine.run_prompt(
        session=session,
        prompt_event=UserPromptEvent(
            prompt="Hello",
            model_id="qwen2.5-coder-7b-q4_k_m",
            thinking_mode=False,
            autonomy_mode="autonomous",
        ),
        emit=emit,
        request_approval=approve,
    )
    final_msg = emitted[-1]
    assert getattr(final_msg, "type", "") == "assistant_message"
    assert getattr(final_msg, "done", False) is True
    assert "<think>literal tag</think>" in (getattr(final_msg, "full_text", "") or "")

    # 3) close_session_connections cancels pending approvals and closes active sockets
    manager = WebSocketManager()
    fut = manager.create_approval_future("sid-close", "apr-1")

    class DummyWs:
        def __init__(self) -> None:
            self.closed_code: int | None = None

        async def accept(self) -> None:
            return None

        async def close(self, code: int = 1000, reason: str = "") -> None:
            self.closed_code = code

    dummy = DummyWs()
    await manager.connect("sid-close", dummy)  # type: ignore[arg-type]
    closed_count = await manager.close_session_connections("sid-close", code=4401, reason="Revoked")
    assert closed_count == 1
    assert dummy.closed_code == 4401
    assert fut.cancelled() is True
