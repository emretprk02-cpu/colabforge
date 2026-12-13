from __future__ import annotations

import re
from pathlib import Path
from types import UnionType
from typing import Any, Literal, Union, get_args, get_origin

from fastapi.routing import APIWebSocketRoute
from pydantic import BaseModel

from app.main import create_app
from app.schemas import (
    AssistantMessageEvent,
    AutonomyMode,
    CellExecutionResultEvent,
    CellExecutionStartEvent,
    ClientHeartbeatEvent,
    ClientWsMessage,
    ColabSubscriptionResponse,
    CompatibleModelsResponse,
    ExternalRuntimeInfo,
    ExternalRuntimesResponse,
    GpuInfo,
    HeartbeatRequest,
    HeartbeatResponse,
    IdleSignalAck,
    IdleSignalRequest,
    IdleWarning25mEvent,
    LogoutResponse,
    ModelCatalogEntry,
    ModelDeployRequest,
    ModelDeployResponse,
    NotebookCell,
    NotebookContentResponse,
    NotebookListResponse,
    NotebookSummary,
    OAuthLoginUrlResponse,
    RiskLevel,
    RuntimeAutoClosedEvent,
    RuntimeMetricsEvent,
    RuntimeShape,
    RuntimeSpecOption,
    RuntimeSpecsResponse,
    RuntimeStartRequest,
    RuntimeState,
    RuntimeVariant,
    RuntimeStatusResponse,
    RuntimeStopResponse,
    ServerWsMessage,
    StorageTarget,
    SubscriptionTier,
    ThinkingChunkEvent,
    ThinkingEndEvent,
    ThinkingStartEvent,
    TokenRefreshResponse,
    ToolApprovalRequestEvent,
    ToolApprovalResponseEvent,
    UserProfile,
    UserPromptEvent,
    VramTier,
    WsErrorEvent,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TS_CONTRACT_PATH = PROJECT_ROOT / "apps" / "web" / "src" / "types" / "agent.ts"
TS_API_PATH = PROJECT_ROOT / "apps" / "web" / "src" / "lib" / "api.ts"
TS_SOCKET_PATH = PROJECT_ROOT / "apps" / "web" / "src" / "hooks" / "useAgentSocket.ts"


def _parse_ts_interfaces(ts_source: str) -> dict[str, dict[str, tuple[bool, str]]]:
    """
    Parse `export interface Name { field?: type; ... }` blocks from agent.ts.
    Returns: {InterfaceName: {field_name: (is_optional, normalized_ts_type)}}
    """
    interfaces: dict[str, dict[str, tuple[bool, str]]] = {}
    iface_re = re.compile(r"export\s+interface\s+(\w+)\s*\{(.*?)\n\}", re.DOTALL)
    field_re = re.compile(r"^\s*(\w+)(\?)?\s*:\s*(.+?);\s*$")

    for match in iface_re.finditer(ts_source):
        name, body = match.group(1), match.group(2)
        fields: dict[str, tuple[bool, str]] = {}
        for raw_line in body.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("//") or line.startswith("*"):
                continue
            fmatch = field_re.match(line)
            assert fmatch, f"Could not parse field line in {name}: {line!r}"
            fname = fmatch.group(1)
            optional = fmatch.group(2) == "?"
            ftype = re.sub(r"\s+", " ", fmatch.group(3).strip())
            fields[fname] = (optional, ftype)
        interfaces[name] = fields
    return interfaces


def _parse_ts_type_aliases(ts_source: str) -> dict[str, str]:
    """Parse `export type Name = ...;` definitions from agent.ts."""
    aliases: dict[str, str] = {}
    alias_re = re.compile(r"export\s+type\s+(\w+)\s*=\s*(.*?);", re.DOTALL)
    for match in alias_re.finditer(ts_source):
        name = match.group(1)
        expr = re.sub(r"\s+", " ", match.group(2).strip()).lstrip("| ").strip()
        aliases[name] = expr
    return aliases


def _extract_ts_union_members(expr: str) -> set[str]:
    return {part.strip().strip('"').strip("'") for part in expr.split("|") if part.strip()}


def _py_annotation_to_expected_ts_types(annotation: Any, aliases: dict[str, str]) -> set[str]:
    """
    Convert a Python/Pydantic field type annotation into the set of acceptable normalized TS types.
    """
    origin = get_origin(annotation)
    args = get_args(annotation)

    if origin in (Union, UnionType):
        non_none = [a for a in args if a is not type(None)]
        has_none = len(non_none) != len(args)
        assert len(non_none) == 1, f"Unsupported complex Union: {annotation}"
        inner = _py_annotation_to_expected_ts_types(non_none[0], aliases)
        if has_none:
            return {f"{t} | null" for t in inner}
        return inner

    if origin is Literal:
        vals = set(args)
        matching_alias_names: set[str] = set()
        for alias_name, alias_expr in aliases.items():
            if _extract_ts_union_members(alias_expr) == {str(v) for v in vals}:
                matching_alias_names.add(alias_name)
        inline_literal = " | ".join(f'"{v}"' for v in args)
        return matching_alias_names | {inline_literal}

    if origin is list:
        elem = args[0]
        if get_origin(elem) is dict:
            return {"Record<string, unknown>[]"}
        elem_types = _py_annotation_to_expected_ts_types(elem, aliases)
        return {f"{t}[]" for t in elem_types}

    if origin is dict:
        return {"Record<string, unknown>"}

    if annotation is str:
        return {"string"}
    if annotation in (int, float):
        return {"number"}
    if annotation is bool:
        return {"boolean"}
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return {annotation.__name__}

    raise AssertionError(f"Unhandled Python type annotation: {annotation!r}")


ALL_PYDANTIC_MODELS: list[type[BaseModel]] = [
    # Auth (4 models — Central Auth Proxy PKCE + TokenRefreshResponse)
    UserProfile,
    OAuthLoginUrlResponse,
    TokenRefreshResponse,
    LogoutResponse,
    # Drive (4 models)
    NotebookSummary,
    NotebookListResponse,
    NotebookCell,
    NotebookContentResponse,
    # Runtime (13 models — incl. GPU & High-RAM selector specs, subscription & external runtimes)
    ColabSubscriptionResponse,
    ExternalRuntimeInfo,
    ExternalRuntimesResponse,
    GpuInfo,
    RuntimeSpecOption,
    RuntimeSpecsResponse,
    RuntimeStartRequest,
    RuntimeStatusResponse,
    RuntimeStopResponse,
    HeartbeatRequest,
    HeartbeatResponse,
    IdleSignalRequest,
    IdleSignalAck,
    # Models (4 models)
    ModelCatalogEntry,
    CompatibleModelsResponse,
    ModelDeployRequest,
    ModelDeployResponse,
    # WebSocket Client -> Server (3 events)
    UserPromptEvent,
    ToolApprovalResponseEvent,
    ClientHeartbeatEvent,
    # WebSocket Server -> Client (11 events)
    ThinkingStartEvent,
    ThinkingChunkEvent,
    ThinkingEndEvent,
    ToolApprovalRequestEvent,
    CellExecutionStartEvent,
    CellExecutionResultEvent,
    AssistantMessageEvent,
    IdleWarning25mEvent,
    RuntimeAutoClosedEvent,
    RuntimeMetricsEvent,
    WsErrorEvent,
]


def test_every_pydantic_model_matches_typescript_interface_1_to_1() -> None:
    """
    Programmatically verify 1:1 field names, types, and nullability parity between
    backend/app/schemas/*.py and apps/web/src/types/agent.ts (all 34 models including TokenRefreshResponse).
    """
    ts_src = TS_CONTRACT_PATH.read_text(encoding="utf-8")
    ts_interfaces = _parse_ts_interfaces(ts_src)
    ts_aliases = _parse_ts_type_aliases(ts_src)

    py_model_names = {cls.__name__ for cls in ALL_PYDANTIC_MODELS}
    assert len(py_model_names) == 39
    assert set(ts_interfaces.keys()) == py_model_names, (
        f"Interface set mismatch!\n"
        f"Only in Python: {py_model_names - set(ts_interfaces.keys())}\n"
        f"Only in TS: {set(ts_interfaces.keys()) - py_model_names}"
    )

    for model_cls in ALL_PYDANTIC_MODELS:
        model_name = model_cls.__name__
        ts_fields = ts_interfaces[model_name]
        py_fields = model_cls.model_fields

        assert set(ts_fields.keys()) == set(py_fields.keys()), (
            f"Field name mismatch in {model_name}!\n"
            f"Only in Python: {set(py_fields.keys()) - set(ts_fields.keys())}\n"
            f"Only in TS: {set(ts_fields.keys()) - set(py_fields.keys())}"
        )

        for field_name, field_info in py_fields.items():
            ts_optional, ts_type = ts_fields[field_name]
            expected_ts_types = _py_annotation_to_expected_ts_types(
                field_info.annotation, ts_aliases
            )

            if ts_type not in expected_ts_types:
                ts_union_set = _extract_ts_union_members(ts_type)
                matched_unordered = any(
                    _extract_ts_union_members(exp) == ts_union_set
                    for exp in expected_ts_types
                    if "|" in exp
                )
                assert matched_unordered, (
                    f"Type mismatch on {model_name}.{field_name}: "
                    f"TS has {ts_type!r}, Python expects one of {expected_ts_types!r}"
                )

            if ts_optional:
                assert not field_info.is_required(), (
                    f"{model_name}.{field_name} is optional (?) in TS but required in Python!"
                )


def test_literal_unions_and_ws_discriminated_unions_match_1_to_1() -> None:
    """Verify all shared Literal unions and exact 3 Client + 11 Server WS discriminated unions."""
    ts_src = TS_CONTRACT_PATH.read_text(encoding="utf-8")
    ts_aliases = _parse_ts_type_aliases(ts_src)

    assert _extract_ts_union_members(ts_aliases["RuntimeState"]) == set(get_args(RuntimeState))
    assert _extract_ts_union_members(ts_aliases["VramTier"]) == set(get_args(VramTier))
    assert _extract_ts_union_members(ts_aliases["RuntimeVariant"]) == set(get_args(RuntimeVariant))
    assert _extract_ts_union_members(ts_aliases["RuntimeShape"]) == set(get_args(RuntimeShape))
    assert _extract_ts_union_members(ts_aliases["SubscriptionTier"]) == set(get_args(SubscriptionTier))
    assert _extract_ts_union_members(ts_aliases["AutonomyMode"]) == set(get_args(AutonomyMode))
    assert _extract_ts_union_members(ts_aliases["RiskLevel"]) == set(get_args(RiskLevel))
    assert _extract_ts_union_members(ts_aliases["StorageTarget"]) == set(get_args(StorageTarget))

    py_client_union = get_args(get_args(ClientWsMessage)[0])
    py_client_names = {cls.__name__ for cls in py_client_union}
    ts_client_names = _extract_ts_union_members(ts_aliases["ClientWsMessage"])
    assert len(py_client_names) == 3
    assert ts_client_names == py_client_names

    py_server_union = get_args(get_args(ServerWsMessage)[0])
    py_server_names = {cls.__name__ for cls in py_server_union}
    ts_server_names = _extract_ts_union_members(ts_aliases["ServerWsMessage"])
    assert len(py_server_names) == 11
    assert ts_server_names == py_server_names


def test_frontend_api_routes_match_fastapi_registered_endpoints() -> None:
    """Verify all 14 REST routes (including Central Auth Proxy PKCE routes) + /ws/agent match 1:1."""
    app = create_app()
    openapi_paths = app.openapi()["paths"]
    http_routes: dict[str, set[str]] = {
        path: {method.upper() for method in ops.keys()}
        for path, ops in openapi_paths.items()
    }

    ws_routes: set[str] = set()

    def _collect_ws(routes: list[Any], prefix: str = "") -> None:
        for route in routes:
            if isinstance(route, APIWebSocketRoute):
                ws_routes.add(f"{prefix}{route.path}")
            elif hasattr(route, "original_router"):
                sub = route.original_router
                _collect_ws(sub.routes, prefix=f"{prefix}{getattr(sub, 'prefix', '')}")

    _collect_ws(app.routes)

    expected_rest_contract = {
        ("/auth/login", "GET"),
        ("/auth/callback", "GET"),
        ("/auth/me", "GET"),
        ("/auth/refresh", "POST"),
        ("/auth/logout", "POST"),
        ("/drive/notebooks", "GET"),
        ("/drive/notebooks/{file_id}", "GET"),
        ("/runtime/specs", "GET"),
        ("/runtime/subscription", "GET"),
        ("/runtime/external", "GET"),
        ("/runtime/start", "POST"),
        ("/runtime/stop", "POST"),
        ("/runtime/status", "GET"),
        ("/runtime/heartbeat", "POST"),
        ("/runtime/idle-signal", "POST"),
        ("/models/compatible", "GET"),
        ("/models/deploy", "POST"),
    }
    assert len(expected_rest_contract) == 17

    for path, method in expected_rest_contract:
        assert path in http_routes, f"Missing FastAPI REST route: {path}"
        assert method in http_routes[path], f"Method {method} missing on FastAPI route {path}"

    # Legacy direct-Google-secret routes must be gone
    assert "/auth/google/login" not in http_routes
    assert "/auth/google/callback" not in http_routes

    assert "/ws/agent" in ws_routes, "Missing FastAPI WebSocket route: /ws/agent"

    ts_src = TS_CONTRACT_PATH.read_text(encoding="utf-8")
    for literal_path in (
        "/auth/login",
        "/auth/callback",
        "/auth/me",
        "/auth/refresh",
        "/auth/logout",
        "/drive/notebooks",
        "/runtime/specs",
        "/runtime/subscription",
        "/runtime/external",
        "/runtime/start",
        "/runtime/stop",
        "/runtime/status",
        "/runtime/heartbeat",
        "/runtime/idle-signal",
        "/models/compatible",
        "/models/deploy",
        "/ws/agent",
    ):
        assert f'"{literal_path}"' in ts_src, f"API_ROUTES missing {literal_path}"

    assert "/auth/google/login" not in ts_src
    assert "/auth/google/callback" not in ts_src


def test_frontend_ws_hook_handles_all_11_server_and_3_client_events_without_sid() -> None:
    """Verify useAgentSocket.ts dispatches all 11 ServerWsMessage types and api.ts uses new auth routes."""
    socket_src = TS_SOCKET_PATH.read_text(encoding="utf-8")
    api_src = TS_API_PATH.read_text(encoding="utf-8")

    expected_server_types = (
        "thinking_start",
        "thinking_chunk",
        "thinking_end",
        "tool_approval_request",
        "cell_execution_start",
        "cell_execution_result",
        "assistant_message",
        "idle_warning_25m",
        "runtime_auto_closed",
        "runtime_metrics",
        "error",
    )
    for ev_type in expected_server_types:
        assert f'case "{ev_type}":' in socket_src, (
            f"useAgentSocket.ts does not handle server event type {ev_type!r}"
        )

    for client_type in ("user_prompt", "tool_approval_response", "heartbeat"):
        assert f'type: "{client_type}"' in socket_src, (
            f"useAgentSocket.ts does not send client event type {client_type!r}"
        )

    # Verify frontend API client uses Central Auth Proxy routes & HttpOnly cookies without ?sid=
    assert "API_ROUTES.AUTH_LOGIN" in api_src
    assert "API_ROUTES.AUTH_REFRESH" in api_src
    assert "API_ROUTES.AUTH_ME" in api_src
    assert "API_ROUTES.AUTH_LOGOUT" in api_src
    assert 'credentials: "include"' in api_src
    assert "?sid=" not in api_src
    assert "?sid=" not in socket_src
