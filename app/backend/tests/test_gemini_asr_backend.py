import asyncio

import pytest
from fastapi import HTTPException

from backend.api import translation
from backend.core import translator
from backend.core.config_manager import ConfigManager, migrate_asr, normalize_transcription_engine_flags
from backend.core.config_secrets import mask_secrets, restore_masked_secrets
from backend.core.runtime_profiles import get_asr_capabilities


@pytest.fixture
def manager(tmp_path):
    manager = ConfigManager(tmp_path / "config.yaml")
    manager.config["transcription"]["backend"] = "gemini-api"
    normalize_transcription_engine_flags(manager.config["transcription"])
    return manager


@pytest.mark.parametrize("incoming, expected", [
    ({"use_gemini_transcription_api": True}, "gemini-api"),
    ({"use_gemini_transcription_api": True, "use_openai_transcription_api": True}, "openai-api"),
    ({"transcription_engine": "gemini-api", "use_qwen3_asr": True}, "gemini-api"),
    ({"backend": "sensevoice"}, "sensevoice"),
])
def test_precedence(manager, incoming, expected):
    migrate_asr(manager.config, incoming)
    tr = manager.config["transcription"]
    assert tr["backend"] == expected
    assert tr["use_gemini_transcription_api"] == (expected == "gemini-api")
    assert tr["use_openai_transcription_api"] == (expected == "openai-api")
    assert not tr["use_qwen3_asr"]


@pytest.mark.parametrize("profile", ["cpu", "cuda", "rocm"])
def test_cloud_file_args(manager, profile):
    assert "gemini-api" in get_asr_capabilities(profile, "auto").remote_asr_engines
    config = manager.config
    config["runtime"]["profile"] = profile
    config["input"]["audio_source"] = "file"
    config["translation"]["google_api_key"] = "translation-secret"
    config["transcription"].update(asr_compute_backend="cpu", language="fr")
    args = manager.to_main_args()
    assert args["use_gemini_transcription_api"]
    assert args["gemini_transcription_model"] == "gemini-transcribe-1"
    assert args["gemini_transcription_api_key"] == "translation-secret"
    assert args["language"] == "fr" and not args["asr_no_punctuation"]
    assert not args["preload_asr_model"] and not args["keep_asr_loaded"]
    assert args["asr_compute_backend"] == "auto"


def test_key_override_mask_and_command(manager, monkeypatch):
    keys = "private-first,private-second"
    manager.config["translation"]["google_api_key"] = "translation-secret"
    manager.config["transcription"].update(google_api_key=keys, gemini_transcription_model="custom")
    masked = mask_secrets(manager.config)
    assert keys not in str(masked)
    assert restore_masked_secrets(masked, manager.config)["transcription"]["google_api_key"] == keys
    args = manager.to_main_args()
    monkeypatch.setattr(translator, "_resolve_profile_python", lambda *a: None)
    monkeypatch.setattr(translator, "_get_supported_cli_args", lambda *a: frozenset(args))
    cmd = translator.TranslationContext(args, "test")._build_command()
    assert "--use_gemini_transcription_api" in cmd
    assert cmd[cmd.index("--gemini_transcription_model") + 1] == "custom"
    assert cmd[cmd.index("--gemini_transcription_api_key") + 1] == keys
    redacted = str(translator._redact_command_args(cmd))
    secrets = translator._collect_command_secrets(cmd)
    for key in [*keys.split(","), "translation-secret"]:
        assert key not in redacted
        assert key in secrets


def test_start_without_key(manager, monkeypatch):
    monkeypatch.setattr(translation, "get_config_manager", lambda: manager)
    request = translation.StartTranslationRequest(
        audio_source="file", url="example.wav", translation_enabled=False,
        transcription_engine="gemini-api")
    with pytest.raises(HTTPException) as error:
        asyncio.run(translation.start_translation(request, None))
    assert error.value.status_code == 400
    assert error.value.detail == "Gemini 雲端 ASR 需要 Google API 金鑰"
    assert any(w["message"] == error.value.detail for w in manager.get_config_status())
