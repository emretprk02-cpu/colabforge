from typing import Literal, Optional
from pydantic import BaseModel, Field

RuntimeState = Literal[
    "disconnected",
    "starting",
    "running",
    "warning_25m",
    "stopping",
    "auto_closed",
    "error",
]

VramTier = Literal[
    "16GB_CLASS",
    "24GB_CLASS",
    "40GB_CLASS",
    "80GB_CLASS",
    "OTHER",
]

RuntimeVariant = Literal[
    "VARIANT_GPU",
    "VARIANT_CPU",
    "VARIANT_TPU",
    "VARIANT_UNSPECIFIED",
]

RuntimeShape = Literal[
    "SHAPE_STANDARD",
    "SHAPE_HIGHMEM",
    "SHAPE_UNSPECIFIED",
]

SubscriptionTier = Literal[
    "FREE",
    "PRO",
    "PRO_PLUS",
    "UNKNOWN",
]


class ColabSubscriptionResponse(BaseModel):
    tier: SubscriptionTier = "UNKNOWN"
    label: str = "Bilinmiyor"
    raw_tier: Optional[str] = None
    paid_compute_units_balance: Optional[float] = Field(default=None, ge=0.0)


class ExternalRuntimeInfo(BaseModel):
    name: str
    variant: RuntimeVariant = "VARIANT_UNSPECIFIED"
    accelerator: str = "NONE"
    shape: RuntimeShape = "SHAPE_STANDARD"
    label: str
    managed_by_app: bool = False


class ExternalRuntimesResponse(BaseModel):
    runtimes: list[ExternalRuntimeInfo] = Field(default_factory=list)
    external_count: int = Field(default=0, ge=0)


class GpuInfo(BaseModel):
    name: str = Field(..., description="Hardware GPU model reported by nvidia-smi")
    vram_total_mb: int = Field(..., ge=0)
    vram_free_mb: int = Field(..., ge=0)
    vram_total_gb: float = Field(..., ge=0.0)
    vram_free_gb: float = Field(..., ge=0.0)
    vram_used_gb: float = Field(..., ge=0.0)
    vram_tier: VramTier = Field(..., description="Derived strictly from real VRAM, never plan name")


class RuntimeSpecOption(BaseModel):
    variant: RuntimeVariant = Field(..., description="Colab runtime variant (GPU/CPU/TPU)")
    accelerator: str = Field(..., description="Accelerator name (e.g., T4, L4, A100, NONE)")
    shape: RuntimeShape = Field(..., description="Memory shape (SHAPE_STANDARD or SHAPE_HIGHMEM)")
    eligible: bool = Field(..., description="Whether the authenticated Google account can provision this spec")
    expected_vram_gb: Optional[float] = Field(default=None, ge=0.0, description="Approximate GPU VRAM published by Colab for this accelerator (real value is measured via nvidia-smi after start)")
    expected_ram_gb: Optional[float] = Field(default=None, ge=0.0, description="Approximate system RAM published by Colab for this accelerator+shape (real value is measured via /proc/meminfo after start)")
    label: str = Field(..., description="Human-readable label shown in the IDE GPU selector")


class RuntimeSpecsResponse(BaseModel):
    specs: list[RuntimeSpecOption] = Field(default_factory=list)
    default_accelerator: Optional[str] = Field(default=None)
    default_shape: Optional[RuntimeShape] = Field(default=None)


class RuntimeStartRequest(BaseModel):
    notebook_id: Optional[str] = Field(default=None, description="Optional Drive notebook ID to attach")
    runtime_endpoint: Optional[str] = Field(default=None, description="Optional Colab MCP/runtime target")
    accelerator: Optional[str] = Field(default=None, description="Optional requested GPU accelerator (e.g., T4, L4, A100)")
    shape: Optional[RuntimeShape] = Field(default=None, description="Optional requested memory shape (SHAPE_STANDARD/SHAPE_HIGHMEM)")
    variant: Optional[RuntimeVariant] = Field(default=None, description="Optional requested runtime variant (VARIANT_GPU/VARIANT_CPU)")
    terminate_external_runtimes: bool = Field(default=False, description="Whether the user explicitly confirmed closing external open Colab runtimes via delete_runtime")


class RuntimeStatusResponse(BaseModel):
    session_id: Optional[str] = Field(default=None)
    state: RuntimeState = Field(default="disconnected")
    gpu: Optional[GpuInfo] = Field(default=None)
    system_ram_total_gb: Optional[float] = Field(default=None, ge=0.0, description="Real system RAM measured from /proc/meminfo MemTotal")
    active_model_id: Optional[str] = Field(default=None)
    llama_server_healthy: bool = Field(default=False)
    llama_server_url: str = Field(default="http://127.0.0.1:8080")
    idle_seconds: int = Field(default=0, ge=0)
    remaining_seconds: int = Field(default=1800, ge=0)
    warning_active: bool = Field(default=False)
    last_activity_ts: float = Field(..., description="Unix timestamp of last user/AI activity")
    message: Optional[str] = Field(default=None)


class RuntimeStopResponse(BaseModel):
    ok: bool = True
    state: RuntimeState = "disconnected"
    message: str = "Runtime unassigned cleanly"


class HeartbeatRequest(BaseModel):
    source: Literal["user", "ai", "extend_button"] = Field(default="user")


class HeartbeatResponse(BaseModel):
    ok: bool = True
    last_activity_ts: float
    idle_seconds: int = Field(default=0, ge=0)
    remaining_seconds: int = Field(default=1800, ge=0)


class IdleSignalRequest(BaseModel):
    event: Literal["idle_warning_25m", "runtime_auto_closed"]
    idle_seconds: int = Field(..., ge=0)
    remaining_seconds: int = Field(..., ge=0)
    saved_notebook_path: Optional[str] = Field(default=None)
    saved_log_path: Optional[str] = Field(default=None)
    reason: Optional[str] = Field(default=None)
    session_id: Optional[str] = Field(default=None)
    runtime_session_id: Optional[str] = Field(default=None)


class IdleSignalAck(BaseModel):
    ok: bool = True
    broadcasted_clients: int = Field(default=0, ge=0)
