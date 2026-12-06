from typing import Annotated, Literal, Optional, Union
from pydantic import BaseModel, Field

AutonomyMode = Literal["approved", "autonomous"]
RiskLevel = Literal["low", "medium", "high", "critical"]


# ------------------------------------------------------------------------------
# Client -> Server WebSocket Messages
# ------------------------------------------------------------------------------


class UserPromptEvent(BaseModel):
    type: Literal["user_prompt"] = "user_prompt"
    prompt: str = Field(..., min_length=1)
    model_id: str = Field(..., min_length=1)
    thinking_mode: bool = Field(default=True)
    autonomy_mode: AutonomyMode = Field(default="approved")
    notebook_id: Optional[str] = Field(default=None)
    active_cell_id: Optional[str] = Field(default=None)


class ToolApprovalResponseEvent(BaseModel):
    type: Literal["tool_approval_response"] = "tool_approval_response"
    request_id: str = Field(..., min_length=1)
    approved: bool
    reason: Optional[str] = Field(default=None)


class ClientHeartbeatEvent(BaseModel):
    type: Literal["heartbeat"] = "heartbeat"
    source: Literal["user", "extend_button"] = "user"


ClientWsMessage = Annotated[
    Union[UserPromptEvent, ToolApprovalResponseEvent, ClientHeartbeatEvent],
    Field(discriminator="type"),
]


# ------------------------------------------------------------------------------
# Server -> Client WebSocket Messages
# ------------------------------------------------------------------------------


class ThinkingStartEvent(BaseModel):
    type: Literal["thinking_start"] = "thinking_start"
    turn_id: str
    timestamp: float


class ThinkingChunkEvent(BaseModel):
    type: Literal["thinking_chunk"] = "thinking_chunk"
    turn_id: str
    delta: str


class ThinkingEndEvent(BaseModel):
    type: Literal["thinking_end"] = "thinking_end"
    turn_id: str
    duration_ms: int = Field(..., ge=0)


class ToolApprovalRequestEvent(BaseModel):
    type: Literal["tool_approval_request"] = "tool_approval_request"
    request_id: str
    turn_id: str
    tool_name: str
    target_path: str
    action_summary: str
    diff_before: Optional[str] = Field(default=None)
    diff_after: Optional[str] = Field(default=None)
    requires_drive_protection: bool = Field(default=False)
    risk_level: RiskLevel = Field(default="medium")


class CellExecutionStartEvent(BaseModel):
    type: Literal["cell_execution_start"] = "cell_execution_start"
    execution_id: str
    turn_id: str
    cell_index: int = Field(..., ge=0)
    code: str
    timeout_seconds: int = Field(default=300, ge=1)


class CellExecutionResultEvent(BaseModel):
    type: Literal["cell_execution_result"] = "cell_execution_result"
    execution_id: str
    turn_id: str
    cell_index: int = Field(..., ge=0)
    status: Literal["ok", "error", "timeout", "cancelled"]
    stdout: str = Field(default="")
    stderr: str = Field(default="")
    exit_code: int = Field(default=0)
    duration_ms: int = Field(default=0, ge=0)
    timed_out: bool = Field(default=False)


class AssistantMessageEvent(BaseModel):
    type: Literal["assistant_message"] = "assistant_message"
    turn_id: str
    delta: str = Field(default="")
    done: bool = Field(default=False)
    full_text: Optional[str] = Field(default=None)
    turn_count: int = Field(default=1, ge=1)
    max_turns: int = Field(default=10, ge=1)


class IdleWarning25mEvent(BaseModel):
    type: Literal["idle_warning_25m"] = "idle_warning_25m"
    idle_seconds: int = Field(..., ge=0)
    remaining_seconds: int = Field(..., ge=0)
    message: str


class RuntimeAutoClosedEvent(BaseModel):
    type: Literal["runtime_auto_closed"] = "runtime_auto_closed"
    idle_seconds: int = Field(..., ge=0)
    saved_notebook_path: Optional[str] = Field(default=None)
    saved_log_path: Optional[str] = Field(default=None)
    reason: str


class RuntimeMetricsEvent(BaseModel):
    type: Literal["runtime_metrics"] = "runtime_metrics"
    gpu_name: Optional[str] = Field(default=None)
    vram_total_gb: float = Field(default=0.0, ge=0.0)
    vram_used_gb: float = Field(default=0.0, ge=0.0)
    vram_free_gb: float = Field(default=0.0, ge=0.0)
    idle_seconds: int = Field(default=0, ge=0)
    remaining_seconds: int = Field(default=1800, ge=0)


class WsErrorEvent(BaseModel):
    type: Literal["error"] = "error"
    code: str
    message: str
    recoverable: bool = Field(default=True)


ServerWsMessage = Annotated[
    Union[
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
    ],
    Field(discriminator="type"),
]
