from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .cpu_asr_runtime import HAAS_MODEL_ID
from .hardware_detector import DevicePolicy, RuntimeProfile


SupportStatus = Literal["official", "compatibility", "experimental", "disabled"]
AsrComputeBackend = Literal["auto", "gpu", "cpu"]


@dataclass(frozen=True)
class RuntimeCapabilities:
    profile: RuntimeProfile
    status: SupportStatus
    package_suffix: str
    default_device_policy: DevicePolicy
    allow_integrated_gpu: bool
    qwen3_default_dtype: str
    qwen3_offline_models: tuple[str, ...]
    qwen3_asr_model_ids: tuple[str, ...]
    sensevoice_status: SupportStatus
    sensevoice_models: tuple[str, ...]
    sensevoice_model_ids: tuple[str, ...]
    sensevoice_note: str
    parakeet_status: SupportStatus
    parakeet_models: tuple[str, ...]
    parakeet_model_ids: tuple[str, ...]
    parakeet_note: str
    local_asr_engines: tuple[str, ...]
    remote_asr_engines: tuple[str, ...]


_CAPABILITIES: dict[RuntimeProfile, RuntimeCapabilities] = {
    "cuda": RuntimeCapabilities(
        profile="cuda",
        status="official",
        package_suffix="CUDA",
        default_device_policy="auto_discrete",
        allow_integrated_gpu=False,
        qwen3_default_dtype="bfloat16",
        qwen3_offline_models=("0.6B", "1.7B"),
        qwen3_asr_model_ids=("Qwen/Qwen3-ASR-0.6B", "Qwen/Qwen3-ASR-1.7B"),
        sensevoice_status="compatibility",
        sensevoice_models=("SenseVoiceSmall",),
        sensevoice_model_ids=("iic/SenseVoiceSmall",),
        sensevoice_note="Offline sliced transcription; CPU-capable, GPU acceleration depends on runtime profile.",
        parakeet_status="experimental",
        parakeet_models=("Parakeet TDT 0.6B v3 (25 languages)",),
        parakeet_model_ids=("nvidia/parakeet-tdt-0.6b-v3",),
        parakeet_note="CUDA inference through NVIDIA NeMo.",
        local_asr_engines=("qwen3-asr", "sensevoice", "parakeet-ctc-ja"),
        remote_asr_engines=("openai-api", "gemini-api"),
    ),
    "cpu": RuntimeCapabilities(
        profile="cpu",
        status="compatibility",
        package_suffix="CPU",
        default_device_policy="cpu",
        allow_integrated_gpu=False,
        qwen3_default_dtype="float32",
        qwen3_offline_models=("0.6B INT8 (sherpa-onnx)", "1.7B INT8 (sherpa-onnx)"),
        qwen3_asr_model_ids=("Qwen/Qwen3-ASR-0.6B", "Qwen/Qwen3-ASR-1.7B"),
        sensevoice_status="official",
        sensevoice_models=("SenseVoiceSmall INT8 (sherpa-onnx)",),
        sensevoice_model_ids=("iic/SenseVoiceSmall",),
        sensevoice_note="INT8 CPU inference through sherpa-onnx; no PyTorch runtime is used.",
        parakeet_status="official",
        parakeet_models=("Parakeet TDT 0.6B v3 INT8 (25 languages)", "Haas v1.5（日文・CPU）", "Cohere 2B（多語・CPU 高準確）", "Cohere Nano（多語・CPU 快速）"),
        parakeet_model_ids=("nvidia/parakeet-tdt-0.6b-v3", HAAS_MODEL_ID, "CohereLabs/cohere-transcribe-2.0", "CohereLabs/cohere-transcribe-2.0-nano"),
        parakeet_note="Quantized CPU inference through sherpa-onnx; independent from NVIDIA NeMo/CUDA.",
        local_asr_engines=("qwen3-asr", "sensevoice", "parakeet-ctc-ja"),
        remote_asr_engines=("openai-api", "gemini-api"),
    ),
    "rocm": RuntimeCapabilities(
        profile="rocm",
        status="experimental",
        package_suffix="ROCm-Experimental",
        default_device_policy="auto_discrete",
        allow_integrated_gpu=False,
        qwen3_default_dtype="bfloat16",
        qwen3_offline_models=("0.6B", "1.7B"),
        qwen3_asr_model_ids=("Qwen/Qwen3-ASR-0.6B", "Qwen/Qwen3-ASR-1.7B"),
        sensevoice_status="experimental",
        sensevoice_models=("SenseVoiceSmall",),
        sensevoice_model_ids=("iic/SenseVoiceSmall",),
        sensevoice_note="ROCm support requires AMD machine validation; package-level validation is not enough.",
        parakeet_status="disabled",
        parakeet_models=(),
        parakeet_model_ids=(),
        parakeet_note="NVIDIA Parakeet depends on NVIDIA NeMo/CUDA and is not exposed in ROCm packages.",
        local_asr_engines=("qwen3-asr", "sensevoice"),
        remote_asr_engines=("openai-api", "gemini-api"),
    ),
}


def get_runtime_capabilities(profile: str | None) -> RuntimeCapabilities:
    normalized = normalize_runtime_profile(profile)
    return _CAPABILITIES[normalized]


def normalize_asr_compute_backend(value: str | None, package_profile: str | None) -> AsrComputeBackend:
    """Normalize the independently selectable ASR compute backend.

    CPU packages cannot provide a GPU ASR runtime. CUDA and ROCm packages keep
    ``auto`` as a user-facing choice, which currently prefers their packaged
    GPU runtime and can be extended with runtime failure fallback later.
    """
    profile = normalize_runtime_profile(package_profile)
    if profile == "cpu":
        return "cpu"
    normalized = str(value or "auto").strip().lower()
    return normalized if normalized in {"auto", "gpu", "cpu"} else "auto"  # type: ignore[return-value]


def effective_asr_compute_backend(value: str | None, package_profile: str | None) -> Literal["gpu", "cpu"]:
    normalized = normalize_asr_compute_backend(value, package_profile)
    return "cpu" if normalized == "cpu" else "gpu"


def get_asr_capabilities(package_profile: str | None, compute_backend: str | None) -> RuntimeCapabilities:
    effective = effective_asr_compute_backend(compute_backend, package_profile)
    return _CAPABILITIES["cpu" if effective == "cpu" else normalize_runtime_profile(package_profile)]


def normalize_runtime_profile(profile: str | None) -> RuntimeProfile:
    normalized = str(profile or "cuda").strip().lower()
    if normalized in _CAPABILITIES:
        return normalized  # type: ignore[return-value]
    return "cuda"


def default_runtime_config(profile: str | None = None) -> dict[str, object]:
    capabilities = get_runtime_capabilities(profile)
    return {
        "profile": capabilities.profile,
        "device_policy": capabilities.default_device_policy,
        "device_index": None,
        "device_name": "",
        "allow_integrated_gpu": capabilities.allow_integrated_gpu,
    }
