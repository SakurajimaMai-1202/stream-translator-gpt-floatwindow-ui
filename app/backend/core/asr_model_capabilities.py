from __future__ import annotations

from typing import Any, Literal


LanguageMode = Literal["fixed", "limited", "multilingual"]

QWEN3_LANGUAGES = (
    "zh", "en", "yue", "ar", "de", "fr", "es", "pt", "id", "it",
    "ko", "ru", "th", "vi", "ja", "tr", "hi", "ms", "nl", "sv",
    "da", "fi", "pl", "cs", "fil", "fa", "el", "ro", "hu", "mk",
)

COHERE_MODEL_IDS = ("CohereLabs/cohere-transcribe-2.0", "CohereLabs/cohere-transcribe-2.0-nano")
COHERE_LANGUAGES = ("ar", "de", "el", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt", "vi", "zh")

PARAKEET_V3_LANGUAGES = (
    "bg", "hr", "cs", "da", "nl", "en", "et", "fi", "fr", "de",
    "el", "hu", "it", "lv", "lt", "mt", "pl", "pt", "ro", "sk",
    "sl", "es", "sv", "ru", "uk",
)

SUPPORTED_UI_LANGUAGES = tuple(
    dict.fromkeys((*QWEN3_LANGUAGES, *PARAKEET_V3_LANGUAGES))
)


def _entry(
    model_id: str,
    engine: str,
    language_mode: LanguageMode,
    supported_languages: tuple[str, ...],
    *,
    default_language: str = "auto",
    note: str = "",
    supports_context: bool = False,
    emits_punctuation: bool = True,
) -> dict[str, Any]:
    return {
        "model_id": model_id,
        "engine": engine,
        "language_mode": language_mode,
        "supported_languages": list(supported_languages),
        "default_language": default_language,
        "note": note,
        "supports_auto_language": language_mode == "multilingual",
        "supports_language_hint": True,
        "supports_context": supports_context,
        "emits_punctuation": emits_punctuation,
        "supported_sources": ["url", "file", "system_audio", "process_audio"],
        "streaming_behavior": "vad_sliced",
    }


ASR_MODEL_CAPABILITIES: dict[str, dict[str, Any]] = {
    "Qwen/Qwen3-ASR-0.6B": _entry(
        "Qwen/Qwen3-ASR-0.6B", "qwen3-asr", "multilingual", QWEN3_LANGUAGES, supports_context=True
    ),
    "Qwen/Qwen3-ASR-1.7B": _entry(
        "Qwen/Qwen3-ASR-1.7B", "qwen3-asr", "multilingual", QWEN3_LANGUAGES, supports_context=True
    ),
    "iic/SenseVoiceSmall": _entry(
        "iic/SenseVoiceSmall",
        "sensevoice",
        "limited",
        ("zh", "yue", "en", "ja", "ko"),
    ),
    # Japanese stream clips contained 。、？ on 2026-12-10, so emits_punctuation=True
    # skips the Japanese punctuation add-on and filler guard.
    **{
        model_id: _entry(model_id, "parakeet-ctc-ja", "limited", COHERE_LANGUAGES, default_language="ja")
        for model_id in COHERE_MODEL_IDS
    },
    "oboroge0/Haas-ja-v1.0-onnx-quantized": _entry(
        "oboroge0/Haas-ja-v1.0-onnx-quantized", "parakeet-ctc-ja", "fixed", ("ja",),
        default_language="ja", note="Japanese-only quantized Haas transducer; CPU sherpa-onnx only.",
        emits_punctuation=False,
    ),
    "nvidia/parakeet-tdt-0.6b-v3": _entry(
        "nvidia/parakeet-tdt-0.6b-v3",
        "parakeet-ctc-ja",
        "multilingual",
        PARAKEET_V3_LANGUAGES,
        note="25-language Parakeet TDT model with automatic language detection; CPU packages use sherpa-onnx INT8.",
    ),
}


def list_asr_model_capabilities() -> list[dict[str, Any]]:
    return [dict(entry) for entry in ASR_MODEL_CAPABILITIES.values()]


def normalize_language_code(language: str | None) -> str:
    normalized = str(language or "auto").strip().lower()
    aliases = {
        "": "auto",
        "zh-tw": "zh",
        "zh-hant": "zh",
        "zh-cn": "zh",
        "zh-hans": "zh",
        "chinese": "zh",
        "english": "en",
        "japanese": "ja",
        "korean": "ko",
        "cantonese": "yue",
        "tl": "fil",
    }
    return aliases.get(normalized, normalized)


def coerce_model_language(model_id: str, requested_language: str | None) -> str:
    capability = ASR_MODEL_CAPABILITIES.get(model_id)
    requested_raw = str(requested_language or "auto").strip().lower().replace("_", "-")
    requested = normalize_language_code(requested_language)
    if not capability:
        return requested
    if capability["language_mode"] == "fixed":
        return str(capability["default_language"])
    supported = capability["supported_languages"]
    if requested == "zh" and requested in supported and requested_raw in {
        "zh-tw", "zh-hant", "zh-cn", "zh-hans",
    }:
        # Capability checks treat all Chinese variants as the same spoken
        # language, while the runtime still needs the original script choice
        # for deterministic OpenCC output normalization.
        return requested_raw
    if model_id in COHERE_MODEL_IDS:
        primary = requested.replace("_", "-").split("-", 1)[0]
        return primary if primary in supported else "ja"
    if requested == "auto" or requested in supported:
        return requested
    return str(capability["default_language"])
