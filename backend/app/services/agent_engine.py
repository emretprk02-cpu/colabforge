from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Literal, Optional

import httpx
from pydantic import BaseModel

from app.config import Settings, get_settings
from app.schemas.ws import (
    AssistantMessageEvent,
    CellExecutionResultEvent,
    CellExecutionStartEvent,
    ThinkingChunkEvent,
    ThinkingEndEvent,
    ThinkingStartEvent,
    ToolApprovalRequestEvent,
    ToolApprovalResponseEvent,
    UserPromptEvent,
    WsErrorEvent,
)
from app.services.colab_bridge import ColabBridge, ColabExecutionResult
from app.services.drive_service import ensure_valid_access_token
from app.services.http_client import managed_http_client
from app.services.sandbox import (
    DRIVE_ROOT,
    WORKSPACE_ROOT,
    SandboxViolationError,
    assess_cell_code_risk,
    build_runtime_audit_wrapped_code,
    build_safe_remote_file_code,
    evaluate_path_access,
)
from app.services.session_store import SessionData, SessionStore, get_session_store
from app.services.ws_manager import ApprovalCancelledError

logger = logging.getLogger(__name__)

OPEN_THINK_TAG = "<think>"
CLOSE_THINK_TAG = "</think>"

MAX_CHAT_HISTORY_MESSAGES = 20
MAX_CHAT_HISTORY_CHARS = 24_000
MAX_STORED_HISTORY_MESSAGES = 40


def _build_trimmed_history(raw_history: list[dict[str, str]]) -> list[dict[str, str]]:
    """
    Build a chronological slice of recent chat history bounded by both
    MAX_CHAT_HISTORY_MESSAGES and MAX_CHAT_HISTORY_CHARS.
    """
    selected: list[dict[str, str]] = []
    total_chars = 0
    for item in reversed(raw_history):
        if len(selected) >= MAX_CHAT_HISTORY_MESSAGES:
            break
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        content = item.get("content")
        if role not in ("user", "assistant"):
            continue
        if not isinstance(content, str) or not content.strip():
            continue
        if total_chars + len(content) > MAX_CHAT_HISTORY_CHARS:
            break
        selected.append({"role": role, "content": content})
        total_chars += len(content)
    selected.reverse()
    return selected

EventEmitter = Callable[[BaseModel], Awaitable[None]]
ApprovalRequester = Callable[[ToolApprovalRequestEvent], Awaitable[ToolApprovalResponseEvent]]


@dataclass(frozen=True)
class ParsedStreamToken:
    kind: Literal["thinking_start", "thinking_chunk", "thinking_end", "text"]
    text: str = ""
    timestamp: float = 0.0
    duration_ms: int = 0


def _longest_tag_prefix_suffix(buffer: str, tag: str) -> int:
    """Return length of the longest suffix of `buffer` that is a proper prefix of `tag`."""
    max_len = min(len(buffer), len(tag) - 1)
    for length in range(max_len, 0, -1):
        if buffer.endswith(tag[:length]):
            return length
    return 0


class ThinkingStreamParser:
    """
    Incremental state machine for separating `<think>...</think>` reasoning spans
    from normal assistant output across arbitrary SSE token chunk boundaries.
    """

    def __init__(self) -> None:
        self._in_thinking: bool = False
        self._buffer: str = ""
        self._thinking_started_perf: Optional[float] = None
        self._reasoning_field_active: bool = False

    @property
    def in_thinking(self) -> bool:
        return self._in_thinking or self._reasoning_field_active

    def feed_reasoning_field(self, reasoning_delta: str) -> list[ParsedStreamToken]:
        """Handle llama-server OpenAI `delta.reasoning_content` chunks."""
        if not reasoning_delta:
            return []
        events: list[ParsedStreamToken] = []
        if not self._reasoning_field_active and not self._in_thinking:
            self._reasoning_field_active = True
            self._thinking_started_perf = time.perf_counter()
            events.append(ParsedStreamToken(kind="thinking_start", timestamp=time.time()))
        events.append(ParsedStreamToken(kind="thinking_chunk", text=reasoning_delta))
        return events

    def feed(self, delta: str) -> list[ParsedStreamToken]:
        if not delta:
            return []

        events: list[ParsedStreamToken] = []
        if self._reasoning_field_active:
            self._reasoning_field_active = False
            duration_ms = self._elapsed_thinking_ms()
            self._thinking_started_perf = None
            events.append(ParsedStreamToken(kind="thinking_end", duration_ms=duration_ms))

        self._buffer += delta

        while self._buffer:
            if not self._in_thinking:
                open_idx = self._buffer.find(OPEN_THINK_TAG)
                if open_idx != -1:
                    before = self._buffer[:open_idx]
                    if before:
                        events.append(ParsedStreamToken(kind="text", text=before))
                    self._buffer = self._buffer[open_idx + len(OPEN_THINK_TAG) :]
                    self._in_thinking = True
                    self._thinking_started_perf = time.perf_counter()
                    events.append(ParsedStreamToken(kind="thinking_start", timestamp=time.time()))
                    continue

                hold = _longest_tag_prefix_suffix(self._buffer, OPEN_THINK_TAG)
                emit_len = len(self._buffer) - hold
                if emit_len > 0:
                    events.append(ParsedStreamToken(kind="text", text=self._buffer[:emit_len]))
                    self._buffer = self._buffer[emit_len:]
                break
            else:
                close_idx = self._buffer.find(CLOSE_THINK_TAG)
                if close_idx != -1:
                    thought = self._buffer[:close_idx]
                    if thought:
                        events.append(ParsedStreamToken(kind="thinking_chunk", text=thought))
                    self._buffer = self._buffer[close_idx + len(CLOSE_THINK_TAG) :]
                    self._in_thinking = False
                    duration_ms = self._elapsed_thinking_ms()
                    self._thinking_started_perf = None
                    events.append(ParsedStreamToken(kind="thinking_end", duration_ms=duration_ms))
                    continue

                hold = _longest_tag_prefix_suffix(self._buffer, CLOSE_THINK_TAG)
                emit_len = len(self._buffer) - hold
                if emit_len > 0:
                    events.append(
                        ParsedStreamToken(kind="thinking_chunk", text=self._buffer[:emit_len])
                    )
                    self._buffer = self._buffer[emit_len:]
                break

        return events

    def flush(self) -> list[ParsedStreamToken]:
        events: list[ParsedStreamToken] = []
        if self._reasoning_field_active:
            self._reasoning_field_active = False
            duration_ms = self._elapsed_thinking_ms()
            self._thinking_started_perf = None
            events.append(ParsedStreamToken(kind="thinking_end", duration_ms=duration_ms))

        if self._in_thinking:
            if self._buffer:
                events.append(ParsedStreamToken(kind="thinking_chunk", text=self._buffer))
                self._buffer = ""
            self._in_thinking = False
            duration_ms = self._elapsed_thinking_ms()
            self._thinking_started_perf = None
            events.append(ParsedStreamToken(kind="thinking_end", duration_ms=duration_ms))
        elif self._buffer:
            events.append(ParsedStreamToken(kind="text", text=self._buffer))
            self._buffer = ""

        return events

    def _elapsed_thinking_ms(self) -> int:
        if self._thinking_started_perf is None:
            return 0
        return max(0, int((time.perf_counter() - self._thinking_started_perf) * 1000))


AGENT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "execute_python_cell",
            "description": (
                "Execute Python code on the active Google Colab GPU runtime "
                "(5-minute hard timeout)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Python code to execute"},
                    "cell_index": {
                        "type": "integer",
                        "description": "Zero-based notebook cell index",
                    },
                },
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_workspace_file",
            "description": (
                "Write or update a text file inside /content/workspace. "
                "Writes under /content/drive always require manual user approval."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Target POSIX path"},
                    "content": {"type": "string", "description": "Full file content"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a text file inside /content/workspace or /content/drive.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Target POSIX path"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_file",
            "description": "Delete a file inside /content/workspace or /content/drive.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Target POSIX path"},
                },
                "required": ["path"],
            },
        },
    },
]


@dataclass
class _StreamedTurnResult:
    full_text: str
    tool_calls: list[dict[str, Any]]


class AgentEngine:
    """
    Autonomous Colab coding agent backed by real llama-server OpenAI SSE streaming,
    incremental `<think>` parsing, strict 10-turn limit, 300s cell execution timeout,
    and canonical workspace/Drive sandbox enforcement.
    """

    def __init__(
        self,
        *,
        settings: Optional[Settings] = None,
        colab_bridge: Optional[ColabBridge] = None,
        http_client: Optional[httpx.AsyncClient] = None,
        store: Optional[SessionStore] = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._colab_bridge = colab_bridge or ColabBridge(settings=self._settings)
        self._http_client = http_client
        self._store = store

    async def _get_valid_access_token(self, session: SessionData) -> str:
        if session.token_expires_at is None or not session.get_refresh_token():
            return session.get_access_token()
        effective_store = self._store or get_session_store()
        return await ensure_valid_access_token(
            session=session,
            settings=self._settings,
            store=effective_store,
            http_client=self._http_client,
        )

    async def _refresh_session_activity(
        self,
        session: SessionData,
        last_remote_touch: float,
        *,
        context: str,
    ) -> float:
        now = time.time()
        was_warning = session.warning_active or session.runtime_state == "warning_25m"
        session.last_activity_ts = now
        session.warning_active = False
        if session.runtime_state == "warning_25m":
            session.runtime_state = "running"

        if session.runtime_session_id and (was_warning or (now - last_remote_touch) >= 60.0):
            try:
                token = await self._get_valid_access_token(session)
                runtime_sid = session.runtime_session_id
                if not runtime_sid:
                    return 0.0 if was_warning else last_remote_touch
                await self._colab_bridge.touch_activity_file(
                    access_token=token,
                    runtime_session_id=runtime_sid,
                    timestamp=now,
                    runtime_endpoint=session.runtime_endpoint,
                )
                return now
            except Exception as touch_exc:
                logger.debug("Non-fatal activity touch error %s: %s", context, touch_exc)
                if was_warning:
                    return 0.0
        return last_remote_touch

    async def run_prompt(
        self,
        *,
        session: SessionData,
        prompt_event: UserPromptEvent,
        emit: EventEmitter,
        request_approval: ApprovalRequester,
    ) -> None:
        max_turns = self._settings.max_autonomous_turns
        timeout_seconds = self._settings.cell_execution_timeout_seconds

        system_prompt = self._build_system_prompt(prompt_event)
        history_msgs = _build_trimmed_history(session.chat_history)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            *history_msgs,
            {"role": "user", "content": prompt_event.prompt},
        ]

        last_full_text = ""
        last_turn_id = f"turn-{uuid.uuid4().hex[:12]}"
        current_turn = 1
        last_remote_touch = (
            0.0
            if (session.warning_active or session.runtime_state == "warning_25m")
            else session.last_activity_ts
        )

        try:
            for turn_count in range(1, max_turns + 1):
                current_turn = turn_count
                turn_id = f"turn-{uuid.uuid4().hex[:12]}"
                last_turn_id = turn_id
                last_remote_touch = await self._refresh_session_activity(
                    session,
                    last_remote_touch,
                    context="during run_prompt",
                )

                try:
                    stream_result = await self._stream_llama_turn(
                        session=session,
                        llama_server_url=session.llama_server_url or self._settings.llama_server_base_url,
                        model_id=prompt_event.model_id,
                        messages=messages,
                        turn_id=turn_id,
                        turn_count=turn_count,
                        max_turns=max_turns,
                        thinking_mode=prompt_event.thinking_mode,
                        emit=emit,
                    )
                except Exception as exc:
                    logger.exception("llama-server streaming error on turn %s", turn_count)
                    await emit(
                        WsErrorEvent(
                            code="llama_server_error",
                            message=f"Failed to stream from llama-server: {exc}",
                            recoverable=True,
                        )
                    )
                    await emit(
                        AssistantMessageEvent(
                            turn_id=last_turn_id,
                            delta="",
                            done=True,
                            full_text=last_full_text,
                            turn_count=current_turn,
                            max_turns=max_turns,
                        )
                    )
                    return

                last_full_text = stream_result.full_text

                if not stream_result.tool_calls:
                    if last_full_text.strip():
                        session.chat_history.append(
                            {"role": "user", "content": prompt_event.prompt}
                        )
                        session.chat_history.append(
                            {"role": "assistant", "content": last_full_text}
                        )
                        if len(session.chat_history) > MAX_STORED_HISTORY_MESSAGES:
                            del session.chat_history[:-MAX_STORED_HISTORY_MESSAGES]
                    await emit(
                        AssistantMessageEvent(
                            turn_id=turn_id,
                            delta="",
                            done=True,
                            full_text=stream_result.full_text,
                            turn_count=turn_count,
                            max_turns=max_turns,
                        )
                    )
                    return

                messages.append(
                    {
                        "role": "assistant",
                        "content": stream_result.full_text or None,
                        "tool_calls": stream_result.tool_calls,
                    }
                )

                for tc in stream_result.tool_calls:
                    tool_result_str = await self._execute_tool_call(
                        session=session,
                        prompt_event=prompt_event,
                        turn_id=turn_id,
                        tool_call=tc,
                        timeout_seconds=timeout_seconds,
                        emit=emit,
                        request_approval=request_approval,
                    )
                    last_remote_touch = await self._refresh_session_activity(
                        session,
                        last_remote_touch,
                        context="after tool call",
                    )

                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "name": tc["function"]["name"],
                            "content": tool_result_str,
                        }
                    )

                if turn_count == max_turns:
                    if last_full_text.strip():
                        session.chat_history.append(
                            {"role": "user", "content": prompt_event.prompt}
                        )
                        session.chat_history.append(
                            {"role": "assistant", "content": last_full_text}
                        )
                        if len(session.chat_history) > MAX_STORED_HISTORY_MESSAGES:
                            del session.chat_history[:-MAX_STORED_HISTORY_MESSAGES]
                    await emit(
                        WsErrorEvent(
                            code="max_turns_reached",
                            message=(
                                f"Autonomous agent stopped after reaching the safety limit "
                                f"of {max_turns} turns."
                            ),
                            recoverable=True,
                        )
                    )
                    await emit(
                        AssistantMessageEvent(
                            turn_id=last_turn_id,
                            delta="",
                            done=True,
                            full_text=last_full_text,
                            turn_count=max_turns,
                            max_turns=max_turns,
                        )
                    )
                    return
        except ApprovalCancelledError as exc:
            try:
                await emit(
                    WsErrorEvent(
                        code="approval_cancelled",
                        message=str(exc) or "Tool approval request was cancelled.",
                        recoverable=True,
                    )
                )
                await emit(
                    AssistantMessageEvent(
                        turn_id=last_turn_id,
                        delta="",
                        done=True,
                        full_text=last_full_text,
                        turn_count=current_turn,
                        max_turns=max_turns,
                    )
                )
            except Exception:
                logger.debug("Failed to emit approval_cancelled event on disconnected socket.")
            return
        except asyncio.CancelledError:
            current_task = asyncio.current_task()
            if current_task is not None and current_task.cancelling() > 0:
                raise
            try:
                await emit(
                    WsErrorEvent(
                        code="approval_cancelled",
                        message="Tool approval request was cancelled.",
                        recoverable=True,
                    )
                )
                await emit(
                    AssistantMessageEvent(
                        turn_id=last_turn_id,
                        delta="",
                        done=True,
                        full_text=last_full_text,
                        turn_count=current_turn,
                        max_turns=max_turns,
                    )
                )
            except Exception:
                logger.debug("Failed to emit cancellation event on disconnected socket.")
            return
        except Exception as exc:
            logger.exception("Unexpected error during agent run_prompt")
            try:
                await emit(
                    WsErrorEvent(
                        code="agent_internal_error",
                        message=f"Agent execution failed unexpectedly: {exc}",
                        recoverable=True,
                    )
                )
                await emit(
                    AssistantMessageEvent(
                        turn_id=last_turn_id,
                        delta="",
                        done=True,
                        full_text=last_full_text,
                        turn_count=current_turn,
                        max_turns=max_turns,
                    )
                )
            except Exception:
                logger.debug("Failed to emit final error event on disconnected socket.")

    def _build_system_prompt(self, prompt_event: UserPromptEvent) -> str:
        thinking_directive = (
            "Wrap internal step-by-step reasoning inside <think>...</think> before your final answer."
            if prompt_event.thinking_mode
            else "Respond directly without <think> blocks."
        )
        return (
            "You are the Colab Agent IDE autonomous GPU coding assistant. "
            "Your writable workspace sandbox is strictly /content/workspace. "
            "Never attempt path traversal outside /content/workspace. "
            "Any write or delete inside /content/drive requires explicit manual user approval. "
            f"{thinking_directive}"
        )

    async def _stream_llama_turn(
        self,
        *,
        session: SessionData,
        llama_server_url: str,
        model_id: str,
        messages: list[dict[str, Any]],
        turn_id: str,
        turn_count: int,
        max_turns: int,
        thinking_mode: bool,
        emit: EventEmitter,
    ) -> _StreamedTurnResult:
        url = f"{llama_server_url.rstrip('/')}/v1/chat/completions"
        payload: dict[str, Any] = {
            "model": model_id,
            "messages": messages,
            "stream": True,
            "tools": AGENT_TOOLS,
            "tool_choice": "auto",
        }

        parser = ThinkingStreamParser()
        assistant_chunks: list[str] = []
        tool_call_accumulators: dict[int, dict[str, Any]] = {}
        unindexed_id_to_idx: dict[str, int] = {}
        last_unindexed_idx: Optional[int] = None

        def _next_tool_idx() -> int:
            return (max(tool_call_accumulators) + 1) if tool_call_accumulators else 0

        def _accumulate_tool_calls(raw_tool_calls: Any) -> None:
            nonlocal last_unindexed_idx
            if not isinstance(raw_tool_calls, list):
                return
            for tc_delta in raw_tool_calls:
                if not isinstance(tc_delta, dict):
                    continue
                raw_idx = tc_delta.get("index")
                tc_id = tc_delta.get("id")
                fn = tc_delta.get("function") or {}
                fn_name = fn.get("name") if isinstance(fn, dict) else None

                if isinstance(raw_idx, int) and not isinstance(raw_idx, bool):
                    idx = raw_idx
                elif isinstance(tc_id, str) and tc_id:
                    if tc_id in unindexed_id_to_idx:
                        idx = unindexed_id_to_idx[tc_id]
                    else:
                        idx = _next_tool_idx()
                        unindexed_id_to_idx[tc_id] = idx
                    last_unindexed_idx = idx
                elif (
                    last_unindexed_idx is not None
                    and last_unindexed_idx in tool_call_accumulators
                    and not (
                        isinstance(fn_name, str)
                        and fn_name
                        and tool_call_accumulators[last_unindexed_idx]["function"]["name"]
                    )
                ):
                    idx = last_unindexed_idx
                else:
                    idx = _next_tool_idx()
                    last_unindexed_idx = idx

                acc = tool_call_accumulators.setdefault(
                    idx,
                    {
                        "id": tc_delta.get("id") or f"call_{uuid.uuid4().hex[:10]}",
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    },
                )
                if tc_delta.get("id"):
                    acc["id"] = tc_delta["id"]
                if isinstance(fn, dict):
                    if isinstance(fn_name, str) and fn_name:
                        if not acc["function"]["name"]:
                            acc["function"]["name"] = fn_name
                        elif fn_name != acc["function"]["name"] and not acc["function"]["name"].endswith(fn_name):
                            acc["function"]["name"] += fn_name
                    fn_args = fn.get("arguments")
                    if isinstance(fn_args, str) and fn_args:
                        acc["function"]["arguments"] += fn_args

        try:
            async with managed_http_client(
                self._http_client,
                timeout=float(self._settings.llama_server_timeout_seconds),
            ) as client:
                async with client.stream(
                    "POST",
                    url,
                    json=payload,
                    headers={"Accept": "text/event-stream"},
                ) as response:
                    if response.status_code >= 400:
                        body = await response.aread()
                        raise RuntimeError(
                            f"llama-server returned HTTP {response.status_code}: "
                            f"{body.decode('utf-8', errors='replace')[:300]}"
                        )

                    async for raw_line in response.aiter_lines():
                        line = raw_line.strip()
                        if not line or line.startswith(":"):
                            continue
                        if not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break

                        try:
                            chunk_obj = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue

                        choices = chunk_obj.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}

                        reasoning_delta = delta.get("reasoning_content")
                        if isinstance(reasoning_delta, str) and reasoning_delta:
                            tokens = parser.feed_reasoning_field(reasoning_delta)
                            await self._emit_parsed_tokens(
                                tokens=tokens,
                                turn_id=turn_id,
                                turn_count=turn_count,
                                max_turns=max_turns,
                                thinking_mode=thinking_mode,
                                assistant_chunks=assistant_chunks,
                                emit=emit,
                            )

                        content_delta = delta.get("content")
                        if isinstance(content_delta, str) and content_delta:
                            if thinking_mode:
                                tokens = parser.feed(content_delta)
                            else:
                                tokens = [ParsedStreamToken(kind="text", text=content_delta)]
                            await self._emit_parsed_tokens(
                                tokens=tokens,
                                turn_id=turn_id,
                                turn_count=turn_count,
                                max_turns=max_turns,
                                thinking_mode=thinking_mode,
                                assistant_chunks=assistant_chunks,
                                emit=emit,
                            )

                        _accumulate_tool_calls(delta.get("tool_calls"))
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError):
            if not session.runtime_session_id:
                raise
            token = await self._get_valid_access_token(session)
            from urllib.parse import urlparse as _urlparse

            llama_port = _urlparse(llama_server_url).port or 8080
            completion = await self._colab_bridge.relay_remote_llama_chat_completion(
                access_token=token,
                runtime_session_id=session.runtime_session_id,
                payload=payload,
                runtime_endpoint=session.runtime_endpoint,
                port=llama_port,
                timeout_seconds=self._settings.llama_server_timeout_seconds,
            )
            choices = completion.get("choices") or []
            if choices and isinstance(choices[0], dict):
                msg = choices[0].get("message") or {}
                reasoning = msg.get("reasoning_content")
                if isinstance(reasoning, str) and reasoning:
                    await self._emit_parsed_tokens(
                        tokens=parser.feed_reasoning_field(reasoning),
                        turn_id=turn_id,
                        turn_count=turn_count,
                        max_turns=max_turns,
                        thinking_mode=thinking_mode,
                        assistant_chunks=assistant_chunks,
                        emit=emit,
                    )
                content = msg.get("content")
                if isinstance(content, str) and content:
                    tokens = (
                        parser.feed(content)
                        if thinking_mode
                        else [ParsedStreamToken(kind="text", text=content)]
                    )
                    await self._emit_parsed_tokens(
                        tokens=tokens,
                        turn_id=turn_id,
                        turn_count=turn_count,
                        max_turns=max_turns,
                        thinking_mode=thinking_mode,
                        assistant_chunks=assistant_chunks,
                        emit=emit,
                    )
                raw_calls = msg.get("tool_calls")
                if isinstance(raw_calls, list):
                    for idx, tc in enumerate(raw_calls):
                        if isinstance(tc, dict):
                            tc_with_idx = dict(tc)
                            if tc_with_idx.get("index") is None:
                                tc_with_idx["index"] = idx
                            _accumulate_tool_calls([tc_with_idx])

        flushed = parser.flush()
        await self._emit_parsed_tokens(
            tokens=flushed,
            turn_id=turn_id,
            turn_count=turn_count,
            max_turns=max_turns,
            thinking_mode=thinking_mode,
            assistant_chunks=assistant_chunks,
            emit=emit,
        )

        ordered_calls = [tool_call_accumulators[idx] for idx in sorted(tool_call_accumulators)]
        return _StreamedTurnResult(
            full_text="".join(assistant_chunks),
            tool_calls=ordered_calls,
        )

    async def _emit_parsed_tokens(
        self,
        *,
        tokens: list[ParsedStreamToken],
        turn_id: str,
        turn_count: int,
        max_turns: int,
        thinking_mode: bool,
        assistant_chunks: list[str],
        emit: EventEmitter,
    ) -> None:
        for token in tokens:
            if token.kind == "thinking_start":
                if thinking_mode:
                    await emit(ThinkingStartEvent(turn_id=turn_id, timestamp=token.timestamp))
            elif token.kind == "thinking_chunk":
                if thinking_mode:
                    await emit(ThinkingChunkEvent(turn_id=turn_id, delta=token.text))
            elif token.kind == "thinking_end":
                if thinking_mode:
                    await emit(ThinkingEndEvent(turn_id=turn_id, duration_ms=token.duration_ms))
            elif token.kind == "text" and token.text:
                assistant_chunks.append(token.text)
                await emit(
                    AssistantMessageEvent(
                        turn_id=turn_id,
                        delta=token.text,
                        done=False,
                        full_text=None,
                        turn_count=turn_count,
                        max_turns=max_turns,
                    )
                )

    async def _execute_tool_call(
        self,
        *,
        session: SessionData,
        prompt_event: UserPromptEvent,
        turn_id: str,
        tool_call: dict[str, Any],
        timeout_seconds: int,
        emit: EventEmitter,
        request_approval: ApprovalRequester,
    ) -> str:
        fn_name = tool_call.get("function", {}).get("name", "")
        raw_args = tool_call.get("function", {}).get("arguments", "{}")
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) and raw_args.strip() else {}
        except json.JSONDecodeError as exc:
            await emit(
                WsErrorEvent(
                    code="invalid_tool_arguments",
                    message=f"Model emitted malformed JSON arguments for {fn_name}: {exc}",
                    recoverable=True,
                )
            )
            return json.dumps({"ok": False, "error": f"Invalid JSON arguments: {exc}"})

        if not isinstance(args, dict):
            await emit(
                WsErrorEvent(
                    code="invalid_tool_arguments",
                    message=f"Tool arguments for {fn_name} must be a JSON object.",
                    recoverable=True,
                )
            )
            return json.dumps({"ok": False, "error": "Tool arguments must be a JSON object."})

        try:
            if fn_name in ("write_workspace_file", "read_file", "delete_file"):
                return await self._handle_file_tool(
                    session=session,
                    prompt_event=prompt_event,
                    turn_id=turn_id,
                    tool_name=fn_name,
                    args=args,
                    timeout_seconds=timeout_seconds,
                    emit=emit,
                    request_approval=request_approval,
                )

            if fn_name == "execute_python_cell":
                return await self._handle_execute_cell_tool(
                    session=session,
                    prompt_event=prompt_event,
                    turn_id=turn_id,
                    args=args,
                    timeout_seconds=timeout_seconds,
                    emit=emit,
                    request_approval=request_approval,
                )

            return json.dumps({"ok": False, "error": f"Unknown tool: {fn_name}"})
        except (asyncio.CancelledError, ApprovalCancelledError):
            raise
        except Exception as exc:
            logger.exception("Tool execution failed for %s", fn_name)
            await emit(
                WsErrorEvent(
                    code="tool_execution_error",
                    message=f"Tool '{fn_name}' failed: {exc}",
                    recoverable=True,
                )
            )
            return json.dumps({"ok": False, "error": str(exc)})

    async def _handle_file_tool(
        self,
        *,
        session: SessionData,
        prompt_event: UserPromptEvent,
        turn_id: str,
        tool_name: str,
        args: dict[str, Any],
        timeout_seconds: int,
        emit: EventEmitter,
        request_approval: ApprovalRequester,
    ) -> str:
        raw_path = str(args.get("path", ""))
        operation: Literal["read", "write", "delete"] = (
            "read"
            if tool_name == "read_file"
            else ("delete" if tool_name == "delete_file" else "write")
        )

        try:
            decision = evaluate_path_access(raw_path, operation, prompt_event.autonomy_mode)
        except SandboxViolationError as exc:
            await emit(
                WsErrorEvent(
                    code="sandbox_violation",
                    message=str(exc),
                    recoverable=True,
                )
            )
            return json.dumps({"ok": False, "error": str(exc)})

        if not session.runtime_session_id:
            err_msg = "No active Colab GPU runtime session. Start a runtime before file operations."
            await emit(WsErrorEvent(code="runtime_not_started", message=err_msg, recoverable=True))
            return json.dumps({"ok": False, "error": err_msg})

        diff_before: Optional[str] = None
        diff_after: Optional[str] = str(args.get("content", "")) if operation == "write" else None

        if decision.requires_approval:
            if operation in ("write", "delete"):
                read_res = await self._read_remote_file_preview(
                    session=session,
                    canonical_path=decision.canonical_path,
                )
                diff_before = read_res

            approval_req = ToolApprovalRequestEvent(
                request_id=f"apr-{uuid.uuid4().hex[:12]}",
                turn_id=turn_id,
                tool_name=tool_name,
                target_path=decision.canonical_path,
                action_summary=decision.reason,
                diff_before=diff_before,
                diff_after=diff_after,
                requires_drive_protection=decision.requires_drive_protection,
                risk_level=decision.risk_level,
            )
            try:
                approval_resp = await request_approval(approval_req)
            except asyncio.CancelledError:
                current_task = asyncio.current_task()
                if current_task is not None and current_task.cancelling() > 0:
                    raise
                raise ApprovalCancelledError("Tool approval request was cancelled.") from None
            if not approval_resp.approved:
                return json.dumps(
                    {
                        "ok": False,
                        "denied": True,
                        "reason": approval_resp.reason or "User denied tool execution.",
                    }
                )
            if not session.runtime_session_id:
                err_msg = "Active Colab GPU runtime session ended while waiting for tool approval."
                await emit(WsErrorEvent(code="runtime_not_started", message=err_msg, recoverable=True))
                return json.dumps({"ok": False, "error": err_msg})

        allowed_root = (
            DRIVE_ROOT
            if decision.canonical_path == DRIVE_ROOT
            or decision.canonical_path.startswith(f"{DRIVE_ROOT}/")
            else WORKSPACE_ROOT
        )

        if operation == "read":
            code = build_safe_remote_file_code(
                operation="read",
                canonical_path=decision.canonical_path,
                allowed_root=allowed_root,
            )
        elif operation == "write":
            content = str(args.get("content", ""))
            code = build_safe_remote_file_code(
                operation="write",
                canonical_path=decision.canonical_path,
                allowed_root=allowed_root,
                content=content,
            )
        else:
            code = build_safe_remote_file_code(
                operation="delete",
                canonical_path=decision.canonical_path,
                allowed_root=allowed_root,
            )

        token = await self._get_valid_access_token(session)
        exec_result = await self._colab_bridge.execute_code(
            access_token=token,
            runtime_session_id=session.runtime_session_id,
            code=code,
            timeout_seconds=timeout_seconds,
            runtime_endpoint=session.runtime_endpoint,
        )
        return json.dumps(
            {
                "ok": exec_result.status == "ok",
                "path": decision.canonical_path,
                "stdout": exec_result.stdout,
                "stderr": exec_result.stderr,
                "exit_code": exec_result.exit_code,
                "timed_out": exec_result.timed_out,
            }
        )

    async def _handle_execute_cell_tool(
        self,
        *,
        session: SessionData,
        prompt_event: UserPromptEvent,
        turn_id: str,
        args: dict[str, Any],
        timeout_seconds: int,
        emit: EventEmitter,
        request_approval: ApprovalRequester,
    ) -> str:
        code = str(args.get("code", ""))
        raw_cell_index = args.get("cell_index", 0)
        try:
            cell_index = max(0, int(raw_cell_index)) if raw_cell_index is not None else 0
        except (ValueError, TypeError):
            cell_index = 0
        if not code.strip():
            return json.dumps({"ok": False, "error": "Code cannot be empty."})

        if not session.runtime_session_id:
            err_msg = "No active Colab GPU runtime session. Start a runtime before executing code."
            await emit(WsErrorEvent(code="runtime_not_started", message=err_msg, recoverable=True))
            return json.dumps({"ok": False, "error": err_msg})

        risk = assess_cell_code_risk(code, prompt_event.autonomy_mode)
        user_approved = False

        if risk.requires_approval:
            approval_req = ToolApprovalRequestEvent(
                request_id=f"apr-{uuid.uuid4().hex[:12]}",
                turn_id=turn_id,
                tool_name="execute_python_cell",
                target_path=risk.target_path,
                action_summary=(
                    risk.reason
                    if risk.requires_drive_protection or risk.risk_level == "high"
                    else f"Execute Python cell #{cell_index} on active Colab GPU runtime."
                ),
                diff_before=None,
                diff_after=code,
                requires_drive_protection=risk.requires_drive_protection,
                risk_level=risk.risk_level,
            )
            try:
                approval_resp = await request_approval(approval_req)
            except asyncio.CancelledError:
                current_task = asyncio.current_task()
                if current_task is not None and current_task.cancelling() > 0:
                    raise
                raise ApprovalCancelledError("Tool approval request was cancelled.") from None
            if not approval_resp.approved:
                return json.dumps(
                    {
                        "ok": False,
                        "denied": True,
                        "reason": approval_resp.reason or "User denied cell execution.",
                    }
                )
            if not session.runtime_session_id:
                err_msg = "Active Colab GPU runtime session ended while waiting for tool approval."
                await emit(WsErrorEvent(code="runtime_not_started", message=err_msg, recoverable=True))
                return json.dumps({"ok": False, "error": err_msg})
            user_approved = True

        execution_id = f"exec-{uuid.uuid4().hex[:12]}"
        await emit(
            CellExecutionStartEvent(
                execution_id=execution_id,
                turn_id=turn_id,
                cell_index=cell_index,
                code=code,
                timeout_seconds=timeout_seconds,
            )
        )

        # Layer-2 runtime defense: enforce sys.addaudithook realpath sandbox on Colab
        sandboxed_code = build_runtime_audit_wrapped_code(
            code,
            allow_drive_writes=(user_approved and risk.requires_drive_protection),
            allow_process_exec=(user_approved and risk.requires_process_exec),
        )

        started = time.perf_counter()
        try:
            token = await self._get_valid_access_token(session)
            exec_res: ColabExecutionResult = await asyncio.wait_for(
                self._colab_bridge.execute_code(
                    access_token=token,
                    runtime_session_id=session.runtime_session_id,
                    code=sandboxed_code,
                    timeout_seconds=timeout_seconds,
                    runtime_endpoint=session.runtime_endpoint,
                ),
                timeout=float(timeout_seconds),
            )
        except asyncio.TimeoutError:
            elapsed = int((time.perf_counter() - started) * 1000)
            exec_res = ColabExecutionResult(
                status="timeout",
                stdout="",
                stderr=f"Cell execution exceeded the {timeout_seconds}-second safety timeout.",
                exit_code=-1,
                duration_ms=elapsed,
                timed_out=True,
            )

        await emit(
            CellExecutionResultEvent(
                execution_id=execution_id,
                turn_id=turn_id,
                cell_index=cell_index,
                status=exec_res.status,
                stdout=exec_res.stdout,
                stderr=exec_res.stderr,
                exit_code=exec_res.exit_code,
                duration_ms=exec_res.duration_ms,
                timed_out=exec_res.timed_out,
            )
        )

        return json.dumps(
            {
                "ok": exec_res.status == "ok",
                "status": exec_res.status,
                "stdout": exec_res.stdout,
                "stderr": exec_res.stderr,
                "exit_code": exec_res.exit_code,
                "timed_out": exec_res.timed_out,
                "duration_ms": exec_res.duration_ms,
            }
        )

    async def _read_remote_file_preview(
        self,
        *,
        session: SessionData,
        canonical_path: str,
    ) -> Optional[str]:
        if not session.runtime_session_id:
            return None
        allowed_root = (
            DRIVE_ROOT
            if canonical_path == DRIVE_ROOT or canonical_path.startswith(f"{DRIVE_ROOT}/")
            else WORKSPACE_ROOT
        )
        code = build_safe_remote_file_code(
            operation="preview",
            canonical_path=canonical_path,
            allowed_root=allowed_root,
        )
        try:
            token = await self._get_valid_access_token(session)
            res = await self._colab_bridge.execute_code(
                access_token=token,
                runtime_session_id=session.runtime_session_id,
                code=code,
                timeout_seconds=15,
                runtime_endpoint=session.runtime_endpoint,
            )
            return res.stdout if res.exit_code == 0 else None
        except Exception:
            return None
