from typing import Literal, Optional
from pydantic import BaseModel, Field

StorageTarget = Literal["nvme", "nvme_and_gdrive"]


class ModelCatalogEntry(BaseModel):
    id: str = Field(..., description="Unique catalog model identifier")
    name: str = Field(..., description="Human-readable model name")
    family: str = Field(..., description="Model family (e.g., Qwen2.5-Coder, DeepSeek-R1)")
    parameters_b: float = Field(..., gt=0.0)
    quantization: str = Field(..., description="GGUF quantization tag (e.g., Q4_K_M)")
    hf_repo_id: str = Field(..., description="Real Hugging Face repository ID")
    gguf_filename: str = Field(..., description="GGUF filename inside the Hugging Face repo")
    model_weight_gb: float = Field(..., gt=0.0)
    kv_cache_q8_0_gb: float = Field(..., gt=0.0)
    cuda_overhead_gb: float = Field(default=1.5, ge=0.0)
    required_vram_gb: float = Field(..., gt=0.0)
    recommended_ctx: int = Field(..., ge=2048)
    supports_thinking: bool = Field(default=False)
    tags: list[str] = Field(default_factory=list, description="Capability tags (e.g., coding, systems, cybersec, uncensored)")
    compatible: bool = Field(..., description="True iff required_vram_gb <= available_vram_gb")
    locked_reason: Optional[str] = Field(default=None)


class CompatibleModelsResponse(BaseModel):
    available_vram_gb: float = Field(..., ge=0.0)
    gpu_name: Optional[str] = Field(default=None)
    formula: str = Field(default="model_weight_gb + kv_cache_q8_0_gb + 1.5")
    models: list[ModelCatalogEntry] = Field(default_factory=list)


class ModelDeployRequest(BaseModel):
    model_id: str = Field(..., min_length=1)
    context_length: Optional[int] = Field(default=None, ge=2048, le=131072)
    storage_target: StorageTarget = Field(
        default="nvme",
        description="'nvme' = fast ephemeral Colab NVMe only; 'nvme_and_gdrive' = also persist a copy in the user's Google Drive cache folder",
    )


class ModelDeployResponse(BaseModel):
    ok: bool
    model_id: str
    model_path: str
    llama_server_url: str
    context_length: int
    healthy: bool
    message: str
    storage_target: StorageTarget = Field(default="nvme")
    loaded_from_drive_cache: bool = Field(default=False, description="True if the GGUF was restored from Google Drive instead of Hugging Face")
    drive_cached: bool = Field(default=False, description="True if a copy of the GGUF exists in the user's Google Drive cache after deploy")
    drive_file_id: Optional[str] = Field(default=None)
