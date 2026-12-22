"""Channel / session quick-switch presets (built-in + user-defined).

Presets intentionally allowlist only non-secret session settings (language,
style, terminology categories, provisional/buffer modes) so API keys, cookies,
and passwords are never stored inside presets.
"""
from __future__ import annotations

import copy
import re
import time
from typing import Any

PRESET_ALLOWED_FIELDS: dict[str, tuple[str, ...]] = {
    "transcription": ("language",),
    "translation": (
        "target_language",
        "provisional_translation_mode",
        "startup_audio_buffer_mode",
        "hy_mt2_style_text",
        "index_translate_style_text",
    ),
    "terminology": (
        "use_terminology_glossary",
        "active_categories",
        "contextual_disambiguation",
    ),
}

BUILTIN_SESSION_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "vtuber_chat",
        "name": "VTuber 雜談",
        "description": "日→繁中、Hololive 術語、情境消歧、即時原文預覽",
        "builtin": True,
        "settings": {
            "transcription": {"language": "ja"},
            "translation": {
                "target_language": "Traditional Chinese",
                "provisional_translation_mode": "original_preview",
                "startup_audio_buffer_mode": "low_latency",
                "hy_mt2_style_text": "自然、簡潔、口語化的台灣繁體中文直播字幕",
            },
            "terminology": {
                "use_terminology_glossary": True,
                "active_categories": ["general_chat", "hololive_vtuber"],
                "contextual_disambiguation": True,
            },
        },
    },
    {
        "id": "cosplay_chat",
        "name": "Cosplay 雜談",
        "description": "日→繁中、Cosplay 與活動術語、情境消歧、即時原文預覽",
        "builtin": True,
        "settings": {
            "transcription": {"language": "ja"},
            "translation": {
                "target_language": "Traditional Chinese",
                "provisional_translation_mode": "original_preview",
                "startup_audio_buffer_mode": "low_latency",
                "hy_mt2_style_text": "自然、簡潔、口語化的台灣繁體中文直播字幕，適合 Coser 雜談與活動分享，保留口語與專有名詞。",
            },
            "terminology": {
                "use_terminology_glossary": True,
                "active_categories": ["general_chat", "cosplay"],
                "contextual_disambiguation": True,
            },
        },
    },
    {
        "id": "general_video",
        "name": "一般影片",
        "description": "通用術語、即時原文預覽、低延遲開頭緩衝",
        "builtin": True,
        "settings": {
            "transcription": {"language": "ja"},
            "translation": {
                "target_language": "Traditional Chinese",
                "provisional_translation_mode": "original_preview",
                "startup_audio_buffer_mode": "low_latency",
                "hy_mt2_style_text": "使用自然、簡潔的台灣繁體中文直播字幕；保留原文語氣，不要補充原文沒有的資訊；只輸出譯文。",
            },
            "terminology": {
                "use_terminology_glossary": True,
                "active_categories": ["general_chat"],
                "contextual_disambiguation": False,
            },
        },
    },
    {
        "id": "en_tech_keynote",
        "name": "英文科技發表會",
        "description": "英→繁中、科技發表會詞語表、保留產品型號與規格數字、即時原文預覽",
        "builtin": True,
        "settings": {
            "transcription": {"language": "en"},
            "translation": {
                "target_language": "Traditional Chinese",
                "provisional_translation_mode": "original_preview",
                "startup_audio_buffer_mode": "low_latency",
                "hy_mt2_style_text": "自然、專業、簡潔的台灣繁體中文科技發表會字幕，保留英文專有名詞、產品型號、規格數字與縮寫，不自行補充資訊。",
            },
            "terminology": {
                "use_terminology_glossary": True,
                "active_categories": ["general_chat", "tech_keynote"],
                "contextual_disambiguation": False,
            },
        },
    },
)

BUILTIN_PRESET_IDS = frozenset(item["id"] for item in BUILTIN_SESSION_PRESETS)
_ID_SAFE_RE = re.compile(r"[^a-zA-Z0-9_-]+")


def sanitize_preset_settings(raw_settings: Any) -> dict[str, dict[str, Any]]:
    """Keep only allowlisted non-secret session fields."""
    if not isinstance(raw_settings, dict):
        return {}
    cleaned: dict[str, dict[str, Any]] = {}
    for section, allowed_keys in PRESET_ALLOWED_FIELDS.items():
        source = raw_settings.get(section)
        if not isinstance(source, dict):
            continue
        section_out: dict[str, Any] = {}
        for key in allowed_keys:
            if key not in source:
                continue
            value = source[key]
            if key == "active_categories":
                if isinstance(value, list):
                    section_out[key] = [str(item).strip() for item in value if str(item).strip()]
            elif key in ("use_terminology_glossary", "contextual_disambiguation"):
                section_out[key] = bool(value)
            elif value is not None:
                section_out[key] = str(value).strip()
        if section_out:
            cleaned[section] = section_out
    return cleaned


def snapshot_current_session_settings(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Extract a safe preset snapshot from the current saved config."""
    return sanitize_preset_settings(config)


def normalize_custom_presets(raw_list: Any) -> list[dict[str, Any]]:
    """Normalize persisted custom presets from config.ui.session_presets."""
    if not isinstance(raw_list, list):
        return []
    result: list[dict[str, Any]] = []
    seen: set[str] = set(BUILTIN_PRESET_IDS)
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        raw_id = str(item.get("id") or "").strip()
        preset_id = _ID_SAFE_RE.sub("_", raw_id).strip("_")
        if not preset_id or preset_id in seen:
            continue
        seen.add(preset_id)
        result.append({
            "id": preset_id,
            "name": name[:40],
            "description": str(item.get("description") or "").strip()[:120],
            "builtin": False,
            "settings": sanitize_preset_settings(item.get("settings")),
        })
    return result


def list_all_presets(config: dict[str, Any]) -> list[dict[str, Any]]:
    ui = config.get("ui") if isinstance(config, dict) else {}
    custom = normalize_custom_presets((ui or {}).get("session_presets"))
    return [copy.deepcopy(item) for item in BUILTIN_SESSION_PRESETS] + custom


def find_preset(config: dict[str, Any], preset_id: str) -> dict[str, Any] | None:
    target = str(preset_id or "").strip()
    if not target:
        return None
    for preset in list_all_presets(config):
        if preset["id"] == target:
            return preset
    return None


def make_custom_preset(
    name: str,
    config: dict[str, Any],
    *,
    description: str = "",
    preset_id: str | None = None,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("場次名稱不可為空白")
    if preset_id:
        clean_id = _ID_SAFE_RE.sub("_", str(preset_id).strip()).strip("_")
        if not clean_id or clean_id in BUILTIN_PRESET_IDS:
            raise ValueError("不可覆蓋內建場次設定檔")
    else:
        clean_id = f"custom_{int(time.time() * 1000)}"
    preset_settings = (
        sanitize_preset_settings(settings)
        if settings is not None
        else snapshot_current_session_settings(config)
    )
    return {
        "id": clean_id,
        "name": clean_name[:40],
        "description": str(description or "").strip()[:120],
        "builtin": False,
        "settings": preset_settings,
    }


def coerce_preset_language_for_config(
    safe_patch: dict[str, dict[str, Any]],
    config: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Keep preset transcription.language compatible with fixed/limited ASR models in advanced mode."""
    from backend.core.asr_model_capabilities import coerce_model_language

    transcription_patch = safe_patch.get("transcription")
    if not isinstance(transcription_patch, dict) or "language" not in transcription_patch:
        return safe_patch
    if str((config.get("interface") or {}).get("mode") or "").strip().lower() == "simple":
        return safe_patch

    tx = config.get("transcription") if isinstance(config, dict) else {}
    backend = str(tx.get("backend") or "").strip().lower().replace("_", "-")
    if tx.get("use_sensevoice_asr") or backend == "sensevoice":
        model_id = str(tx.get("sensevoice_model") or "iic/SenseVoiceSmall").strip()
    elif tx.get("use_nemo_asr") or backend == "parakeet-ctc-ja":
        model_id = str(tx.get("nemo_asr_model") or "nvidia/parakeet-tdt-0.6b-v3").strip()
    elif tx.get("use_qwen3_asr") or backend == "qwen3-asr":
        model_id = str(tx.get("qwen3_asr_model") or "Qwen/Qwen3-ASR-1.7B").strip()
    else:
        return safe_patch

    transcription_patch["language"] = coerce_model_language(model_id, transcription_patch["language"])
    return safe_patch
