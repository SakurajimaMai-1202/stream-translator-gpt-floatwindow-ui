import asyncio
import base64
import json

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from backend.api import routes, translation
from backend.core import admin_auth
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
def test_cloud_file_args(manager, profile, monkeypatch):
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
    assert args["asr_compute_backend"] == "cpu"
    selection = []
    monkeypatch.setattr(translator, "_resolve_profile_python", lambda *a: selection.append(a))
    monkeypatch.setattr(translator, "_get_supported_cli_args", lambda *a: frozenset(args))
    translator.TranslationContext(args, "test")._build_command()
    assert selection == [(profile, "cpu" if profile == "cpu" else "gpu")]


def test_key_override_mask_and_command(manager, monkeypatch):
    keys = "private-first,private-second"
    manager.config["translation"]["google_api_key"] = "translation-secret"
    manager.config["transcription"].update(google_api_key=keys, gemini_transcription_model="custom")
    manager.config["translation"]["gemini_base_url"] = "https://gateway.test/v1beta/"
    manager.config["terminology"]["glossary_to_asr_prompt"] = True
    masked = mask_secrets(manager.config)
    assert keys not in str(masked)
    assert restore_masked_secrets(masked, manager.config)["transcription"]["google_api_key"] == keys
    args = manager.to_main_args()
    monkeypatch.setattr(translator, "_resolve_profile_python", lambda *a: None)
    monkeypatch.setattr(translator, "_get_supported_cli_args", lambda *a: frozenset(args))
    cmd = translator.TranslationContext(args, "test")._build_command()
    assert "--use_gemini_transcription_api" in cmd
    assert cmd[cmd.index("--gemini_transcription_base_url") + 1] == "https://gateway.test/v1beta"
    assert "--gemini_transcription_vocabulary" in cmd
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


@pytest.mark.parametrize("model", ["gemini-transcribe-1", "gemini-3.5-transcribe", "custom"])
@pytest.mark.parametrize("base", ["http://insecure.test", "https://", "https://user:pass@example.test",
                                  "https://host:bad", "https://host?key=private"])
def test_script_and_base(manager, model, base):
    manager.config["transcription"].update(language="zh-tw", gemini_transcription_model=model)
    manager.config["translation"]["gemini_base_url"] = base
    args = manager.to_main_args()
    assert args["language"] == "zh-tw"
    assert args["gemini_transcription_base_url"] == "https://generativelanguage.googleapis.com/v1beta"


def test_gemini_admin_endpoint(manager, monkeypatch):
    app = FastAPI()
    routes.register_routes(app)
    monkeypatch.setattr(routes, "get_config_manager", lambda: manager)
    monkeypatch.setattr(admin_auth, "get_admin_token", lambda: "admin-token")
    manager.config["translation"].update(google_api_key="fallback-key", gemini_base_url="https://gateway.test/v1")
    manager.config["transcription"]["google_api_key"] = "saved-key"
    masked = mask_secrets(manager.config)["transcription"]["google_api_key"]
    calls = []

    def handle(request):
        assert str(request.url) == "https://gateway.test/v1/interactions"
        payload = json.loads(request.content)
        assert payload["model"] == "custom"
        assert base64.b64decode(payload["input"][0]["data"])[44:] == bytes(32000)
        key = request.headers["x-goog-api-key"]
        calls.append(key)
        if key == "invalid-key":
            return httpx.Response(403, json={"error": {"message": key}})
        return httpx.Response(200, json={"steps": []})

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handle)))

    async def post(key=None, host="127.0.0.1", token="admin-token"):
        transport = httpx.ASGITransport(app=app, client=(host, 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            return await client.post("/api/asr/gemini-test", headers={admin_auth.TOKEN_HEADER: token},
                                     json={"model": "custom", "key": key})

    assert asyncio.run(post(host="192.168.1.2")).status_code == 403
    assert asyncio.run(post(token="wrong")).status_code == 403
    assert not calls
    for key in (None, masked, "", "new-key"):
        result = asyncio.run(post(key)).json()
        assert result["ok"] and "-key" not in str(result)
    result = asyncio.run(post("invalid-key")).json()
    assert not result["ok"] and "金鑰無效" in result["message"] and "invalid-key" not in str(result)
    assert calls == ["saved-key", "saved-key", "fallback-key", "new-key", "invalid-key"]
