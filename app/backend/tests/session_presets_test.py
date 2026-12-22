"""Tests for channel / session quick-switch presets."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api import config as config_api_module
from backend.core.config_manager import ConfigManager
from backend.core.session_presets import (
    BUILTIN_PRESET_IDS,
    sanitize_preset_settings,
    snapshot_current_session_settings,
)


def _make_client(tmp_path, monkeypatch):
    manager = ConfigManager(tmp_path / "config.yaml")
    monkeypatch.setattr(config_api_module, "get_config_manager", lambda: manager)
    monkeypatch.setattr(config_api_module, "publish_app_event", lambda *a, **kw: None)
    app = FastAPI()
    app.include_router(config_api_module.router, prefix="/api")
    return TestClient(app), manager


def test_sanitize_preset_settings_strips_secrets_and_unknown_keys():
    raw = {
        "transcription": {"language": "ja", "openai_api_key": "sk-secret"},
        "translation": {
            "target_language": "Traditional Chinese",
            "openai_api_key": "sk-secret-2",
            "google_api_key": "AIza-secret",
            "provisional_translation_mode": "original_preview",
            "custom_models": [{"api_key": "secret"}],
        },
        "terminology": {
            "active_categories": ["general_chat", "hololive_vtuber"],
            "contextual_disambiguation": True,
        },
        "server": {"lan_admin_password": "secret"},
    }
    cleaned = sanitize_preset_settings(raw)
    assert cleaned == {
        "transcription": {"language": "ja"},
        "translation": {
            "target_language": "Traditional Chinese",
            "provisional_translation_mode": "original_preview",
        },
        "terminology": {
            "active_categories": ["general_chat", "hololive_vtuber"],
            "contextual_disambiguation": True,
        },
    }


def test_session_presets_crud_and_apply_preserve_api_keys(tmp_path, monkeypatch):
    client, manager = _make_client(tmp_path, monkeypatch)
    manager.update_section(
        "translation",
        {
            "openai_api_key": "sk-keep-me-safe",
            "google_api_key": "AIzaKeepMeSafe",
            "provisional_translation_mode": "provisional_translate",
            "startup_audio_buffer_mode": "low_latency",
        },
    )

    # 1. List includes built-ins
    res = client.get("/api/config/session-presets")
    assert res.status_code == 200
    body = res.json()
    ids = {item["id"] for item in body["presets"]}
    assert BUILTIN_PRESET_IDS.issubset(ids)

    # 2. Save current config as custom preset without leaking API keys
    res = client.post("/api/config/session-presets", json={"name": "星街雜談"})
    assert res.status_code == 200
    saved = res.json()["preset"]
    assert saved["name"] == "星街雜談"
    assert saved["builtin"] is False
    assert "openai_api_key" not in saved["settings"].get("translation", {})
    assert "google_api_key" not in saved["settings"].get("translation", {})
    assert saved["settings"]["translation"]["provisional_translation_mode"] == "provisional_translate"

    # 3. Apply a built-in preset updates session fields while keeping secrets intact
    res = client.post("/api/config/session-presets/general_video/apply")
    assert res.status_code == 200
    applied = res.json()
    assert applied["active_session_preset"] == "general_video"
    assert applied["config"]["translation"]["provisional_translation_mode"] == "original_preview"
    assert applied["config"]["translation"]["startup_audio_buffer_mode"] == "low_latency"

    # 3b. Apply English tech keynote switches language to English and enables tech_keynote glossary
    res = client.post("/api/config/session-presets/en_tech_keynote/apply")
    assert res.status_code == 200
    en_cfg = res.json()["config"]
    assert en_cfg["transcription"]["language"] == "en"
    assert "tech_keynote" in en_cfg["terminology"]["active_categories"]
    # Secrets remain untouched on disk
    disk_cfg = manager.get_config()
    assert disk_cfg["translation"]["openai_api_key"] == "sk-keep-me-safe"
    assert disk_cfg["translation"]["google_api_key"] == "AIzaKeepMeSafe"

    # 4. Re-apply custom preset restores saved provisional mode
    res = client.post(f"/api/config/session-presets/{saved['id']}/apply")
    assert res.status_code == 200
    assert res.json()["config"]["translation"]["provisional_translation_mode"] == "provisional_translate"

    # 5. Built-in cannot be deleted; custom can be deleted
    res = client.delete("/api/config/session-presets/vtuber_chat")
    assert res.status_code == 400
    res = client.delete(f"/api/config/session-presets/{saved['id']}")
    assert res.status_code == 200
    assert res.json()["active_session_preset"] == ""
    assert all(item["id"] != saved["id"] for item in res.json()["presets"])


def test_snapshot_current_session_settings_never_includes_secrets(tmp_path):
    manager = ConfigManager(tmp_path / "config.yaml")
    cfg = manager.get_config()
    cfg["translation"]["openai_api_key"] = "sk-secret"
    snap = snapshot_current_session_settings(cfg)
    assert "openai_api_key" not in snap.get("translation", {})


def test_apply_english_preset_keeps_japanese_for_fixed_haas_model(tmp_path, monkeypatch):
    from backend.core.cpu_asr_runtime import HAAS_MODEL_ID

    client, manager = _make_client(tmp_path, monkeypatch)
    manager.update_section("interface", {"mode": "advanced"})
    manager.update_section(
        "transcription",
        {
            "backend": "parakeet-ctc-ja",
            "use_nemo_asr": True,
            "use_qwen3_asr": False,
            "use_sensevoice_asr": False,
            "nemo_asr_model": HAAS_MODEL_ID,
            "language": "ja",
        },
    )

    res = client.post("/api/config/session-presets/en_tech_keynote/apply")
    assert res.status_code == 200
    body = res.json()
    assert body["config"]["transcription"]["language"] == "ja"
    assert "tech_keynote" in body["config"]["terminology"]["active_categories"]


def test_apply_english_preset_allows_en_in_simple_mode_even_when_current_model_is_haas(tmp_path, monkeypatch):
    from backend.core.cpu_asr_runtime import HAAS_MODEL_ID

    client, manager = _make_client(tmp_path, monkeypatch)
    manager.update_section("interface", {"mode": "simple"})
    manager.update_section(
        "transcription",
        {
            "backend": "parakeet-ctc-ja",
            "use_nemo_asr": True,
            "use_qwen3_asr": False,
            "use_sensevoice_asr": False,
            "nemo_asr_model": HAAS_MODEL_ID,
            "language": "ja",
        },
    )

    res = client.post("/api/config/session-presets/en_tech_keynote/apply")
    assert res.status_code == 200
    assert res.json()["config"]["transcription"]["language"] == "en"
