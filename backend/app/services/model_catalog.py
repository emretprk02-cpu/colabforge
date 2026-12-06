from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from app.schemas.models import CompatibleModelsResponse, ModelCatalogEntry

CUDA_OVERHEAD_GB: float = 1.5
VRAM_FORMULA_DESCRIPTION = "model_weight_gb + kv_cache_q8_0_gb + 1.5"


@dataclass(frozen=True)
class ModelSpec:
    id: str
    name: str
    family: str
    parameters_b: float
    quantization: str
    hf_repo_id: str
    gguf_filename: str
    model_weight_gb: float
    kv_cache_q8_0_gb: float
    recommended_ctx: int
    supports_thinking: bool = False
    tags: tuple[str, ...] = ()


def calculate_required_vram_gb(
    model_weight_gb: float,
    kv_cache_q8_0_gb: float,
    cuda_overhead_gb: float = CUDA_OVERHEAD_GB,
) -> float:
    """Dynamic VRAM requirement formula: model_weight_gb + kv_cache_q8_0_gb + 1.5."""
    return round(model_weight_gb + kv_cache_q8_0_gb + cuda_overhead_gb, 2)


MODEL_CATALOG: tuple[ModelSpec, ...] = (
    # --- Standard Coding & Thinking Models ---
    ModelSpec(
        id="qwen2.5-coder-7b-q4_k_m",
        name="Qwen2.5-Coder 7B Instruct (Q4_K_M)",
        family="Qwen2.5-Coder",
        parameters_b=7.6,
        quantization="Q4_K_M",
        hf_repo_id="Qwen/Qwen2.5-Coder-7B-Instruct-GGUF",
        gguf_filename="qwen2.5-coder-7b-instruct-q4_k_m.gguf",
        model_weight_gb=4.68,
        kv_cache_q8_0_gb=1.20,
        recommended_ctx=16384,
        supports_thinking=False,
        tags=("coding",),
    ),
    ModelSpec(
        id="deepseek-r1-distill-qwen-7b-q4_k_m",
        name="DeepSeek-R1-Distill-Qwen 7B (Q4_K_M)",
        family="DeepSeek-R1",
        parameters_b=7.6,
        quantization="Q4_K_M",
        hf_repo_id="bartowski/DeepSeek-R1-Distill-Qwen-7B-GGUF",
        gguf_filename="DeepSeek-R1-Distill-Qwen-7B-Q4_K_M.gguf",
        model_weight_gb=4.68,
        kv_cache_q8_0_gb=1.20,
        recommended_ctx=16384,
        supports_thinking=True,
        tags=("thinking", "coding"),
    ),
    # --- Verified Open-Source Coding / Systems / Cybersec GGUF Models ---
    ModelSpec(
        id="qwen2.5-coder-7b-abliterated-q4",
        name="Qwen2.5-Coder 7B Abliterated (Q4_K_M)",
        family="Qwen2.5-Coder",
        parameters_b=7.6,
        quantization="Q4_K_M",
        hf_repo_id="bartowski/Qwen2.5-Coder-7B-Instruct-abliterated-GGUF",
        gguf_filename="Qwen2.5-Coder-7B-Instruct-abliterated-Q4_K_M.gguf",
        model_weight_gb=4.36,
        kv_cache_q8_0_gb=1.20,
        recommended_ctx=16384,
        supports_thinking=False,
        tags=("coding", "systems", "uncensored"),
    ),
    ModelSpec(
        id="whiterabbitneo-2.5-coder-7b-q4",
        name="WhiteRabbitNeo 2.5 Qwen-Coder 7B (Q4_K_M)",
        family="WhiteRabbitNeo",
        parameters_b=7.6,
        quantization="Q4_K_M",
        hf_repo_id="bartowski/WhiteRabbitNeo-2.5-Qwen-2.5-Coder-7B-GGUF",
        gguf_filename="WhiteRabbitNeo-2.5-Qwen-2.5-Coder-7B-Q4_K_M.gguf",
        model_weight_gb=4.36,
        kv_cache_q8_0_gb=1.20,
        recommended_ctx=16384,
        supports_thinking=False,
        tags=("cybersec", "coding", "systems", "uncensored"),
    ),
    ModelSpec(
        id="dolphin3.0-llama3.1-8b-q4",
        name="Dolphin 3.0 Llama 3.1 8B (Q4_K_M)",
        family="Dolphin",
        parameters_b=8.0,
        quantization="Q4_K_M",
        hf_repo_id="dphn/Dolphin3.0-Llama3.1-8B-GGUF",
        gguf_filename="Dolphin3.0-Llama3.1-8B-Q4_K_M.gguf",
        model_weight_gb=4.58,
        kv_cache_q8_0_gb=1.30,
        recommended_ctx=16384,
        supports_thinking=False,
        tags=("coding", "systems", "uncensored"),
    ),
    ModelSpec(
        id="qwen2.5-coder-14b-q4_k_m",
        name="Qwen2.5-Coder 14B Instruct (Q4_K_M)",
        family="Qwen2.5-Coder",
        parameters_b=14.7,
        quantization="Q4_K_M",
        hf_repo_id="Qwen/Qwen2.5-Coder-14B-Instruct-GGUF",
        gguf_filename="qwen2.5-coder-14b-instruct-q4_k_m.gguf",
        model_weight_gb=8.99,
        kv_cache_q8_0_gb=2.40,
        recommended_ctx=16384,
        supports_thinking=False,
        tags=("coding",),
    ),
    ModelSpec(
        id="deepseek-r1-distill-qwen-14b-q4_k_m",
        name="DeepSeek-R1-Distill-Qwen 14B (Q4_K_M)",
        family="DeepSeek-R1",
        parameters_b=14.7,
        quantization="Q4_K_M",
        hf_repo_id="bartowski/DeepSeek-R1-Distill-Qwen-14B-GGUF",
        gguf_filename="DeepSeek-R1-Distill-Qwen-14B-Q4_K_M.gguf",
        model_weight_gb=8.99,
        kv_cache_q8_0_gb=2.40,
        recommended_ctx=16384,
        supports_thinking=True,
        tags=("thinking", "coding"),
    ),
    ModelSpec(
        id="qwen2.5-coder-14b-abliterated-q4",
        name="Qwen2.5-Coder 14B Abliterated (Q4_K_M)",
        family="Qwen2.5-Coder",
        parameters_b=14.7,
        quantization="Q4_K_M",
        hf_repo_id="bartowski/Qwen2.5-Coder-14B-Instruct-abliterated-GGUF",
        gguf_filename="Qwen2.5-Coder-14B-Instruct-abliterated-Q4_K_M.gguf",
        model_weight_gb=8.37,
        kv_cache_q8_0_gb=2.40,
        recommended_ctx=16384,
        supports_thinking=False,
        tags=("coding", "systems", "uncensored"),
    ),
    ModelSpec(
        id="deepseek-r1-14b-abliterated-q4",
        name="DeepSeek-R1 Distill Qwen 14B Abliterated (Q4_K_M)",
        family="DeepSeek-R1",
        parameters_b=14.7,
        quantization="Q4_K_M",
        hf_repo_id="mradermacher/DeepSeek-R1-Distill-Qwen-14B-abliterated-v2-GGUF",
        gguf_filename="DeepSeek-R1-Distill-Qwen-14B-abliterated-v2.Q4_K_M.gguf",
        model_weight_gb=8.37,
        kv_cache_q8_0_gb=2.40,
        recommended_ctx=16384,
        supports_thinking=True,
        tags=("thinking", "cybersec", "coding", "uncensored"),
    ),
    ModelSpec(
        id="dolphin-mistral-24b-venice-q4",
        name="Dolphin Mistral 24B Venice (Q4_K_M)",
        family="Dolphin",
        parameters_b=24.0,
        quantization="Q4_K_M",
        hf_repo_id="bartowski/cognitivecomputations_Dolphin-Mistral-24B-Venice-Edition-GGUF",
        gguf_filename="cognitivecomputations_Dolphin-Mistral-24B-Venice-Edition-Q4_K_M.gguf",
        model_weight_gb=13.35,
        kv_cache_q8_0_gb=2.80,
        recommended_ctx=16384,
        supports_thinking=False,
        tags=("coding", "systems", "cybersec", "uncensored"),
    ),
    ModelSpec(
        id="qwen2.5-coder-14b-q8_0",
        name="Qwen2.5-Coder 14B Instruct (Q8_0)",
        family="Qwen2.5-Coder",
        parameters_b=14.7,
        quantization="Q8_0",
        hf_repo_id="Qwen/Qwen2.5-Coder-14B-Instruct-GGUF",
        gguf_filename="qwen2.5-coder-14b-instruct-q8_0.gguf",
        model_weight_gb=15.70,
        kv_cache_q8_0_gb=2.40,
        recommended_ctx=16384,
        supports_thinking=False,
        tags=("coding",),
    ),
    ModelSpec(
        id="qwen2.5-coder-32b-abliterated-q4",
        name="Qwen2.5-Coder 32B Abliterated (Q4_K_M)",
        family="Qwen2.5-Coder",
        parameters_b=32.5,
        quantization="Q4_K_M",
        hf_repo_id="bartowski/Qwen2.5-Coder-32B-Instruct-abliterated-GGUF",
        gguf_filename="Qwen2.5-Coder-32B-Instruct-abliterated-Q4_K_M.gguf",
        model_weight_gb=18.49,
        kv_cache_q8_0_gb=2.40,
        recommended_ctx=8192,
        supports_thinking=False,
        tags=("coding", "systems", "uncensored"),
    ),
    ModelSpec(
        id="qwen2.5-coder-32b-q4_k_m",
        name="Qwen2.5-Coder 32B Instruct (Q4_K_M)",
        family="Qwen2.5-Coder",
        parameters_b=32.5,
        quantization="Q4_K_M",
        hf_repo_id="Qwen/Qwen2.5-Coder-32B-Instruct-GGUF",
        gguf_filename="qwen2.5-coder-32b-instruct-q4_k_m.gguf",
        model_weight_gb=19.85,
        kv_cache_q8_0_gb=3.60,
        recommended_ctx=16384,
        supports_thinking=False,
        tags=("coding",),
    ),
    ModelSpec(
        id="deepseek-r1-distill-qwen-32b-q4_k_m",
        name="DeepSeek-R1-Distill-Qwen 32B (Q4_K_M)",
        family="DeepSeek-R1",
        parameters_b=32.5,
        quantization="Q4_K_M",
        hf_repo_id="bartowski/DeepSeek-R1-Distill-Qwen-32B-GGUF",
        gguf_filename="DeepSeek-R1-Distill-Qwen-32B-Q4_K_M.gguf",
        model_weight_gb=19.85,
        kv_cache_q8_0_gb=3.60,
        recommended_ctx=16384,
        supports_thinking=True,
        tags=("thinking", "coding"),
    ),
    ModelSpec(
        id="qwen2.5-coder-32b-q8_0",
        name="Qwen2.5-Coder 32B Instruct (Q8_0)",
        family="Qwen2.5-Coder",
        parameters_b=32.5,
        quantization="Q8_0",
        hf_repo_id="Qwen/Qwen2.5-Coder-32B-Instruct-GGUF",
        gguf_filename="qwen2.5-coder-32b-instruct-q8_0.gguf",
        model_weight_gb=34.82,
        kv_cache_q8_0_gb=4.80,
        recommended_ctx=32768,
        supports_thinking=False,
        tags=("coding",),
    ),
    ModelSpec(
        id="llama-3.3-70b-instruct-q4_k_m",
        name="Llama 3.3 70B Instruct (Q4_K_M)",
        family="Llama-3.3",
        parameters_b=70.6,
        quantization="Q4_K_M",
        hf_repo_id="bartowski/Llama-3.3-70B-Instruct-GGUF",
        gguf_filename="Llama-3.3-70B-Instruct-Q4_K_M.gguf",
        model_weight_gb=42.52,
        kv_cache_q8_0_gb=6.40,
        recommended_ctx=16384,
        supports_thinking=False,
        tags=("coding", "general"),
    ),
)

_MODEL_SPEC_BY_ID: dict[str, ModelSpec] = {spec.id: spec for spec in MODEL_CATALOG}


def get_model_spec(model_id: str) -> Optional[ModelSpec]:
    return _MODEL_SPEC_BY_ID.get(model_id)


def evaluate_model_entry(spec: ModelSpec, available_vram_gb: float) -> ModelCatalogEntry:
    required_vram = calculate_required_vram_gb(
        spec.model_weight_gb,
        spec.kv_cache_q8_0_gb,
        CUDA_OVERHEAD_GB,
    )
    is_compatible = required_vram <= available_vram_gb
    locked_reason: Optional[str] = None
    if not is_compatible:
        locked_reason = (
            f"Requires {required_vram:.2f} GB VRAM "
            f"({spec.model_weight_gb:.2f} GB weights + {spec.kv_cache_q8_0_gb:.2f} GB Q8_0 KV + "
            f"{CUDA_OVERHEAD_GB:.1f} GB CUDA overhead), but active GPU has {available_vram_gb:.2f} GB."
        )

    return ModelCatalogEntry(
        id=spec.id,
        name=spec.name,
        family=spec.family,
        parameters_b=spec.parameters_b,
        quantization=spec.quantization,
        hf_repo_id=spec.hf_repo_id,
        gguf_filename=spec.gguf_filename,
        model_weight_gb=spec.model_weight_gb,
        kv_cache_q8_0_gb=spec.kv_cache_q8_0_gb,
        cuda_overhead_gb=CUDA_OVERHEAD_GB,
        required_vram_gb=required_vram,
        recommended_ctx=spec.recommended_ctx,
        supports_thinking=spec.supports_thinking,
        tags=list(spec.tags),
        compatible=is_compatible,
        locked_reason=locked_reason,
    )


def get_compatible_models(
    available_vram_gb: float,
    gpu_name: Optional[str] = None,
) -> CompatibleModelsResponse:
    entries = [evaluate_model_entry(spec, available_vram_gb) for spec in MODEL_CATALOG]
    return CompatibleModelsResponse(
        available_vram_gb=round(available_vram_gb, 2),
        gpu_name=gpu_name,
        formula=VRAM_FORMULA_DESCRIPTION,
        models=entries,
    )
