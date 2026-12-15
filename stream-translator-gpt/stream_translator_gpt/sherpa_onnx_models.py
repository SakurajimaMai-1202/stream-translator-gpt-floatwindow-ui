"""CPU-only sherpa-onnx model registry.

The public model ids stay identical to the CUDA UI/API ids while the CPU
runtime resolves them to pre-exported INT8 sherpa-onnx bundles.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


SHERPA_RELEASE_ROOT = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models"
QWEN3_LEGACY_DECODER_MIN_BYTES = 64 * 1024 * 1024
QWEN3_CORE_FILES = ("conv_frontend.onnx", "encoder.int8.onnx", "decoder.int8.onnx")
QWEN3_REQUIRED_PATHS = (
    *QWEN3_CORE_FILES, "decoder.int8.onnx.data",
    "tokenizer/vocab.json", "tokenizer/merges.txt", "tokenizer/tokenizer_config.json",
)


@dataclass(frozen=True)
class SherpaModelSpec:
    model_id: str
    family: str
    bundle: str
    required_paths: tuple[str, ...]

    @property
    def archive_name(self) -> str:
        if self.family == "haas_transducer":
            raise ValueError("Haas uses pinned individual Hugging Face files, not an archive")
        if self.family == "cohere_transcribe":
            raise ValueError("Cohere uses pinned individual Hugging Face files, not an archive")
        if self.family == "qwen3_asr":
            raise ValueError("Qwen3-ASR uses pinned individual Hugging Face files, not an archive")
        return f"{self.bundle}.tar.bz2"

    @property
    def download_url(self) -> str:
        return f"{SHERPA_RELEASE_ROOT}/{self.archive_name}"


SHERPA_CPU_MODELS: dict[str, SherpaModelSpec] = {
    "nvidia/parakeet-tdt-0.6b-v3": SherpaModelSpec(
        model_id="nvidia/parakeet-tdt-0.6b-v3",
        family="transducer",
        bundle="sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8",
        required_paths=("encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt"),
    ),
    "oboroge0/Haas-ja-v1.0-onnx-quantized": SherpaModelSpec(
        model_id="oboroge0/Haas-ja-v1.0-onnx-quantized",
        family="haas_transducer",
        bundle="Haas-ja-v1.0-onnx-quantized",
        required_paths=("encoder.int8.onnx", "decoder.onnx", "joiner.onnx", "tokens.txt"),
    ),
    "CohereLabs/cohere-transcribe-2.0": SherpaModelSpec(
        model_id="CohereLabs/cohere-transcribe-2.0", family="cohere_transcribe",
        bundle="cohere-transcribe-2.0-sherpa-onnx-int8",
        required_paths=("encoder.onnx", "encoder.onnx.data", "decoder.onnx", "decoder.onnx.data", "tokens.txt"),
    ),
    "CohereLabs/cohere-transcribe-2.0-nano": SherpaModelSpec(
        model_id="CohereLabs/cohere-transcribe-2.0-nano", family="cohere_transcribe",
        bundle="cohere-transcribe-2.0-nano-sherpa-onnx-int8",
        required_paths=("encoder.onnx", "encoder.onnx.data", "decoder.onnx", "decoder.onnx.data", "tokens.txt"),
    ),
    "iic/SenseVoiceSmall": SherpaModelSpec(
        model_id="iic/SenseVoiceSmall",
        family="sense_voice",
        bundle="sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17",
        required_paths=("model.int8.onnx", "tokens.txt"),
    ),
    "Qwen/Qwen3-ASR-0.6B": SherpaModelSpec(
        model_id="Qwen/Qwen3-ASR-0.6B",
        family="qwen3_asr",
        bundle="sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25",
        required_paths=QWEN3_REQUIRED_PATHS,
    ),
    "Qwen/Qwen3-ASR-1.7B": SherpaModelSpec(
        model_id="Qwen/Qwen3-ASR-1.7B",
        family="qwen3_asr",
        bundle="sherpa-onnx-qwen3-asr-1.7B-int8",
        required_paths=QWEN3_REQUIRED_PATHS,
    ),
}


def get_sherpa_model_spec(model_id: str) -> SherpaModelSpec:
    try:
        return SHERPA_CPU_MODELS[model_id]
    except KeyError as exc:
        supported = ", ".join(SHERPA_CPU_MODELS)
        raise ValueError(f"Unsupported CPU sherpa-onnx model: {model_id}. Supported: {supported}") from exc


def get_sherpa_model_root() -> Path:
    configured = os.environ.get("SHERPA_ONNX_MODEL_DIR", "").strip()
    if configured:
        return Path(os.path.expandvars(os.path.expanduser(configured))).resolve()
    return (Path.cwd() / "models" / "sherpa-onnx").resolve()


def resolve_sherpa_model_dir(model_id: str, root: Path | None = None) -> Path:
    spec = get_sherpa_model_spec(model_id)
    model_dir = (root or get_sherpa_model_root()) / spec.bundle
    required_paths = spec.required_paths
    if spec.family in {"haas_transducer", "cohere_transcribe", "qwen3_asr"}:
        if spec.family == "haas_transducer" and not (model_dir / "encoder.int8.onnx").is_file():
            required_paths = ("encoder.quantized.onnx", "encoder.data", *required_paths[1:])
        decoder = model_dir / "decoder.int8.onnx"
        if (spec.family == "qwen3_asr" and not (model_dir / "decoder.int8.onnx.data").exists()
                and decoder.is_file()
                and decoder.stat().st_size >= QWEN3_LEGACY_DECODER_MIN_BYTES
                and (model_dir / "tokenizer").is_dir()):
            required_paths = QWEN3_CORE_FILES
        missing = [name for name in required_paths if not (model_dir / name).is_file()]
    else:
        missing = [name for name in required_paths if not (model_dir / name).exists()]
    if missing:
        raise FileNotFoundError(
            f"CPU sherpa-onnx model is not installed: {model_id}. "
            f"Expected {model_dir}; missing: {', '.join(missing)}"
        )
    return model_dir.resolve()
