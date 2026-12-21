"""Privacy boundary tests for local translation providers.

Ensures that when a local OpenAI-compatible provider (e.g. llama.cpp / Hy-MT3 /
Hy-MT2 / Index-Translate) is configured, neither normal translation, retries,
failures/timeouts, nor provisional preview ever fall back to cloud OpenAI or
Gemini endpoints — even when cloud API keys are present in the environment.
"""
from __future__ import annotations

from types import SimpleNamespace
import queue
import sys
import types

import httpx
import pytest

from stream_translator_gpt.common import TranslationTask
from stream_translator_gpt.llm_translator import LLMClient, ParallelTranslator
from stream_translator_gpt.provisional_translator import ProvisionalTranslatorController


LOCAL_BASE_URL = "http://127.0.0.1:8080/v1"
CLOUD_OPENAI_KEY = "sk-cloud-openai-secret-do-not-leak"
CLOUD_GEMINI_KEY = "AIzaCloudGeminiSecretDoNotLeak12345"
PRIVACY_SENTINEL = "PRIVATE_LOCAL_ONLY_TOKEN_7749"


def _install_network_guards(monkeypatch, *, local_behavior):
    """Intercept OpenAI and Gemini client creation and record all outbound calls."""
    recorded_openai = []
    recorded_gemini = []

    class FakeCompletions:
        def __init__(self, base_url, api_key):
            self._base_url = base_url
            self._api_key = api_key

        def create(self, **params):
            recorded_openai.append({
                "base_url": self._base_url,
                "api_key": self._api_key,
                "params": params,
            })
            return local_behavior(self._base_url, params)

    class FakeOpenAI:
        def __init__(self, *, api_key=None, base_url=None, **kwargs):
            self.api_key = api_key
            self.base_url = base_url
            self.chat = SimpleNamespace(completions=FakeCompletions(base_url, api_key))

        def with_options(self, **kwargs):
            return self

    class ForbiddenGeminiClient:
        def __init__(self, *args, **kwargs):
            recorded_gemini.append({"args": args, "kwargs": kwargs})
            raise AssertionError("Gemini cloud client must never be instantiated in local mode")

    fake_openai_mod = types.ModuleType("openai")
    fake_openai_mod.OpenAI = FakeOpenAI
    monkeypatch.setitem(sys.modules, "openai", fake_openai_mod)

    fake_google_mod = types.ModuleType("google")
    fake_genai_mod = types.ModuleType("google.genai")
    fake_genai_mod.Client = ForbiddenGeminiClient
    fake_genai_types = types.ModuleType("google.genai.types")
    fake_google_mod.genai = fake_genai_mod
    monkeypatch.setitem(sys.modules, "google", fake_google_mod)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai_mod)
    monkeypatch.setitem(sys.modules, "google.genai.types", fake_genai_types)

    monkeypatch.setenv("OPENAI_API_KEY", CLOUD_OPENAI_KEY)
    monkeypatch.setenv("GOOGLE_API_KEY", CLOUD_GEMINI_KEY)
    return recorded_openai, recorded_gemini


def _make_local_client() -> LLMClient:
    return LLMClient(
        llm_type=LLMClient.LLM_TYPE.GPT,
        prompt="翻譯成繁體中文",
        history_size=3,
        model="Hy-MT3-7B-Q8_0",
        proxy=None,
        use_json_result=False,
        base_url=LOCAL_BASE_URL,
        api_key="local-dummy-key",
        provider="openai_compatible",
        translation_target_language="Traditional Chinese",
    )


def _ok_response(text: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))]
    )


def test_local_translation_only_targets_local_endpoint_with_cloud_keys_present(monkeypatch):
    def ok_local(base_url, params):
        assert base_url == LOCAL_BASE_URL
        return _ok_response("這是本地翻譯結果。")

    recorded_openai, recorded_gemini = _install_network_guards(monkeypatch, local_behavior=ok_local)
    client = _make_local_client()

    t1 = TranslationTask(None, (0.0, 1.0))
    t1.transcript = f"秘密メモ {PRIVACY_SENTINEL}"
    client.translate(t1)

    t2 = TranslationTask(None, (1.0, 2.0))
    t2.transcript = "次の文です。"
    client.translate(t2)

    assert t1.translation == "這是本地翻譯結果。"
    assert t2.translation == "這是本地翻譯結果。"
    assert len(recorded_openai) == 2
    assert all(call["base_url"] == LOCAL_BASE_URL for call in recorded_openai)
    assert all(call["api_key"] == "local-dummy-key" for call in recorded_openai)
    assert recorded_gemini == []


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: httpx.ConnectError(f"Connection refused ({CLOUD_OPENAI_KEY})"),
        lambda: httpx.ReadTimeout(f"Local server timeout ({CLOUD_GEMINI_KEY})"),
        lambda: RuntimeError("HTTP 500 local OOM"),
    ],
)
def test_local_failure_and_retry_never_fallback_to_cloud_or_leak_keys(monkeypatch, exc_factory):
    def failing_local(base_url, params):
        assert base_url == LOCAL_BASE_URL
        raise exc_factory()

    recorded_openai, recorded_gemini = _install_network_guards(
        monkeypatch, local_behavior=failing_local
    )
    client = _make_local_client()
    translator = ParallelTranslator(
        llm_client=client,
        timeout=2.0,
        retry_if_translation_fails=True,
        max_concurrency=1,
    )

    task = TranslationTask(None, (0.0, 1.5))
    task.transcript = f"ローカル専用 {PRIVACY_SENTINEL}"
    in_q, out_q = queue.SimpleQueue(), queue.SimpleQueue()
    in_q.put(task)
    in_q.put(None)
    translator.loop(in_q, out_q)
    finished = out_q.get_nowait()
    assert finished is task

    assert task.translation_failed is True
    assert not task.translation
    assert len(recorded_openai) >= 1
    assert all(call["base_url"] == LOCAL_BASE_URL for call in recorded_openai)
    assert recorded_gemini == []
    # Cloud secrets must never appear in recorded errors.
    err_text = str(task.translation_error or "")
    assert CLOUD_OPENAI_KEY not in err_text
    assert CLOUD_GEMINI_KEY not in err_text


def test_provisional_preview_failure_stays_local_and_never_pollutes_context(monkeypatch):
    def failing_local(base_url, params):
        assert base_url == LOCAL_BASE_URL
        raise httpx.ReadTimeout("preview timeout")

    recorded_openai, recorded_gemini = _install_network_guards(
        monkeypatch, local_behavior=failing_local
    )
    client = _make_local_client()
    emitted = []

    def translate_fn(text):
        result = client.translate_preview(text)
        return str((result or {}).get("translation") or "").strip()

    controller = ProvisionalTranslatorController(
        mode="provisional_translate",
        translate_fn=translate_fn,
        emit_fn=emitted.append,
        emit_original_immediately=False,
    )
    controller.submit(1, f"暫譯測試 {PRIVACY_SENTINEL}")
    controller.flush_sync()

    assert len(recorded_openai) == 1
    assert recorded_openai[0]["base_url"] == LOCAL_BASE_URL
    assert recorded_gemini == []
    # Failed provisional translation produces no translated text and leaves primary history clean.
    assert all(not ev.translated and not ev.export_eligible and not ev.context_eligible for ev in emitted)
    assert list(client.history_pairs) == []
    assert list(client._sources) == []


def test_session_reset_and_finalize_block_stale_provisional_emissions():
    emitted = []
    controller = ProvisionalTranslatorController(
        mode="provisional_translate",
        translate_fn=lambda text: f"暫:{text}",
        emit_fn=emitted.append,
        emit_original_immediately=True,
    )
    controller.submit(10, "あと二部隊だよ")
    controller.mark_finalized(10)
    controller.flush_sync()

    # Only the immediate original preview before finalize was emitted; no post-finalize translation.
    assert len(emitted) == 1
    assert emitted[0].state == "provisional"
    assert emitted[0].translated == ""

    # Resetting the session cancels active provisional rows and blocks old segments.
    controller.submit(11, "ちょっと待って")
    cancels = controller.reset_session("session-2")
    assert len(cancels) == 1
    assert cancels[0].segment_id == 11
    assert cancels[0].state == "cancelled"
