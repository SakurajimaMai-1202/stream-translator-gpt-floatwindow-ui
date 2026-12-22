"""Contract tests for unified OptimizerSettings resolution and deduplicated OpenCC normalization."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from stream_translator_gpt.common import TranslationTask
from stream_translator_gpt.hy_mt2_optimizer import (
    OptimizerSettings,
    resolve_optimizer_settings,
)
from stream_translator_gpt import llm_translator, pipeline_runner
from stream_translator_gpt.llm_translator import LLMClient


@pytest.mark.parametrize("family,prefix", [
    ("hy_mt2", "hy_mt2"),
    ("index_translate", "index_translate"),
])
def test_resolve_optimizer_settings_clamps_bounds_consistently(family, prefix):
    high = resolve_optimizer_settings({
        f"{prefix}_optimizer_enabled": True,
        f"{prefix}_context_window": 99,
        f"{prefix}_max_context_chars": 99999,
        f"{prefix}_max_terms": 99,
        f"{prefix}_style": False,
        f"{prefix}_style_text": "台灣口語",
        f"{prefix}_preferences": "保留專有名詞",
        f"{prefix}_debug": True,
    }, family)
    assert high.enabled is True
    assert high.debug is True
    assert high.settings == OptimizerSettings(
        context_window=5,
        max_context_chars=4000,
        max_terms=30,
        style=False,
        style_text="台灣口語",
        preferences="保留專有名詞",
    )

    low = resolve_optimizer_settings({
        f"{prefix}_optimizer_enabled": True,
        f"{prefix}_context_window": -5,
        f"{prefix}_max_context_chars": -100,
        f"{prefix}_max_terms": -3,
        f"{prefix}_style": True,
        f"{prefix}_debug": False,
    }, family)
    assert low.enabled is True
    assert low.debug is False
    assert low.settings == OptimizerSettings(
        context_window=0,
        max_context_chars=0,
        max_terms=0,
        style=True,
        style_text="",
        preferences="",
    )


@pytest.mark.parametrize("family,prefix", [
    ("hy_mt2", "hy_mt2"),
    ("index_translate", "index_translate"),
])
def test_optimizer_glossary_folder_and_aliases_precedence(tmp_path, family, prefix):
    (tmp_path / "vtuber.json").write_text(
        json.dumps({
            "星街すいせい": {"target": "資料夾譯名", "aliases": ["すいちゃん"]},
            "みこち": {"target": "櫻巫女"},
        }),
        encoding="utf-8",
    )
    aliases_json = json.dumps({
        "すいちゃん": "別名不覆蓋資料夾",
        "ころさん": "戌神沁音",
    })
    client = LLMClient(
        llm_type=LLMClient.LLM_TYPE.GPT,
        model="local-model",
        prompt="翻譯成繁體中文",
        history_size=0,
        proxy=None,
        use_json_result=False,
        provider="openai_compatible",
        model_family=family,
        glossary={"星街すいせい": "基底優先譯名"},
        **{
            f"{prefix}_optimizer_enabled": True,
            f"{prefix}_glossary_folder": str(tmp_path),
            f"{prefix}_aliases": aliases_json,
            f"{prefix}_context_window": 10,
            f"{prefix}_max_context_chars": 5000,
            f"{prefix}_max_terms": 50,
        },
    )
    assert client.family_optimizer_enabled is True
    assert client.prompt_strategy.optimizer_settings == OptimizerSettings(
        context_window=5,
        max_context_chars=4000,
        max_terms=30,
        style=True,
        style_text="",
        preferences="",
    )
    assert client.glossary["星街すいせい"] == "基底優先譯名"
    assert client.glossary["すいちゃん"] == "資料夾譯名"
    assert client.glossary["みこち"] == "櫻巫女"
    assert client.glossary["ころさん"] == "戌神沁音"


@pytest.mark.parametrize("bad_aliases", ["{invalid-json", "[1, 2, 3]"])
def test_aliases_error_semantics_preserved(bad_aliases):
    # hy_mt2 silently ignores invalid or non-object aliases JSON.
    hy_client = LLMClient(
        llm_type=LLMClient.LLM_TYPE.GPT,
        model="HY-MT2",
        prompt="翻譯",
        history_size=0,
        proxy=None,
        use_json_result=False,
        provider="openai_compatible",
        model_family="hy_mt2",
        hy_mt2_optimizer_enabled=True,
        hy_mt2_aliases=bad_aliases,
    )
    assert hy_client.family_optimizer_enabled is True
    assert hy_client.glossary == {}

    # index_translate raises ValueError on invalid or non-object aliases JSON.
    with pytest.raises(ValueError):
        LLMClient(
            llm_type=LLMClient.LLM_TYPE.GPT,
            model="Index-Translate-9B",
            prompt="翻譯",
            history_size=0,
            proxy=None,
            use_json_result=False,
            provider="openai_compatible",
            model_family="index_translate",
            index_translate_optimizer_enabled=True,
            index_translate_aliases=bad_aliases,
        )


@pytest.mark.parametrize("family,prefix", [
    ("hy_mt2", "hy_mt2"),
    ("index_translate", "index_translate"),
])
def test_create_translator_uses_clamped_context_window_for_history_size(monkeypatch, family, prefix):
    client_class = Mock(LLM_TYPE=llm_translator.LLMClient.LLM_TYPE)
    monkeypatch.setattr(llm_translator, "LLMClient", client_class)
    monkeypatch.setattr(llm_translator, "ParallelTranslator", Mock())

    pipeline_runner.create_translator({
        "translation_prompt": "翻譯成繁體中文",
        "translation_provider": "openai_compatible",
        "translation_model_family": family,
        "gpt_model": "local-model",
        "translation_history_size": 1,
        f"{prefix}_optimizer_enabled": True,
        f"{prefix}_context_window": 12,
    })

    client_class.assert_called_once()
    assert client_class.call_args.kwargs["history_size"] == 5
    assert client_class.call_args.kwargs[f"{prefix}_optimizer_enabled"] is True


def _make_fake_openai_client(reply_text: str):
    completion = SimpleNamespace(
        id="req-1",
        choices=[SimpleNamespace(
            finish_reason="stop",
            message=SimpleNamespace(content=reply_text),
        )],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )
    completions = SimpleNamespace(create=lambda **kwargs: completion)
    return SimpleNamespace(chat=SimpleNamespace(completions=completions))


@pytest.mark.parametrize("family,optimizer_kwargs", [
    ("generic_chat", {}),
    ("hy_mt2", {"hy_mt2_optimizer_enabled": True}),
    ("index_translate", {"index_translate_optimizer_enabled": True}),
])
def test_single_translate_success_normalizes_translation_at_most_once(
    monkeypatch, family, optimizer_kwargs
):
    real_convert = llm_translator.normalize_translation_script
    translated_calls: list[str] = []

    def counting_convert(text: str, lang: str) -> str:
        translated_calls.append(text)
        return real_convert(text, lang)

    monkeypatch.setattr(llm_translator, "normalize_translation_script", counting_convert)

    client = LLMClient(
        llm_type=LLMClient.LLM_TYPE.GPT,
        model="local-model",
        prompt="翻譯成繁體中文",
        history_size=0,
        proxy=None,
        use_json_result=False,
        provider="openai_compatible",
        model_family=family,
        translation_target_language="Traditional Chinese",
        **optimizer_kwargs,
    )
    client.api_key = "test-key"
    client._openai_clients["test-key"] = _make_fake_openai_client("这个软件正在后台运行。")

    task = TranslationTask(None, (0.0, 1.0))
    task.transcript = "このソフトはバックグラウンドで動いています。"
    client.translate(task)

    assert not task.translation_failed
    assert task.translation == "這個軟件正在後台運行。"
    assert len(translated_calls) == 1


def test_direct_translate_by_gpt_still_normalizes_output(monkeypatch):
    real_convert = llm_translator.normalize_translation_script
    calls: list[str] = []

    def counting_convert(text: str, lang: str) -> str:
        calls.append(text)
        return real_convert(text, lang)

    monkeypatch.setattr(llm_translator, "normalize_translation_script", counting_convert)

    client = LLMClient(
        llm_type=LLMClient.LLM_TYPE.GPT,
        model="local-model",
        prompt="翻譯成繁體中文",
        history_size=0,
        proxy=None,
        use_json_result=False,
        provider="openai_compatible",
        model_family="generic_chat",
        translation_target_language="Traditional Chinese",
    )
    client.api_key = "test-key"
    client._openai_clients["test-key"] = _make_fake_openai_client("这个软件很好用。")

    task = TranslationTask(None, (0.0, 1.0))
    task.transcript = "このソフトは便利です。"
    client._translate_by_gpt(task)

    assert task.translation == "這個軟件很好用。"
    assert len(calls) == 1


def test_glossary_normalization_not_repeated_within_failure_and_across_calls(monkeypatch):
    real_convert = llm_translator.normalize_translation_script
    calls: list[str] = []

    def counting_convert(text: str, lang: str) -> str:
        calls.append(text)
        return real_convert(text, lang)

    monkeypatch.setattr(llm_translator, "normalize_translation_script", counting_convert)

    client = LLMClient(
        llm_type=LLMClient.LLM_TYPE.GPT,
        model="HY-MT2",
        prompt="翻譯成繁體中文",
        history_size=0,
        proxy=None,
        use_json_result=False,
        provider="openai_compatible",
        model_family="hy_mt2",
        hy_mt2_optimizer_enabled=True,
        translation_target_language="Traditional Chinese",
        glossary={"ソフト": "软件"},
    )

    # First call: fails with residual_kana; glossary target "软件" and translation
    # should each be converted only once inside _validate_hy_mt2_output.
    task1 = TranslationTask(None, (0.0, 1.0))
    task1.transcript = "ソフトです"
    task1.translation = "软件很好用ね"
    task1._translation_attempts = 1
    client._prepare_prompt(task1)
    assert client._validate_hy_mt2_output(task1) == "residual_kana"
    assert calls.count("软件") == 1
    assert calls.count("软件很好用ね") == 1

    # Second call with same unchanged glossary: "软件" hits client glossary cache (0 extra calls).
    calls.clear()
    task2 = TranslationTask(None, (1.0, 2.0))
    task2.transcript = "ソフトです"
    task2.translation = "软件很好"
    task2._translation_attempts = 1
    client._prepare_prompt(task2)
    assert client._validate_hy_mt2_output(task2) is None
    assert task2.translation == "軟件很好"
    assert calls == ["软件很好"]


def test_non_idempotent_opencc_not_corrupted_by_double_normalization():
    """OpenCC s2tw is not idempotent: '万一只有一个人' -> '萬一只有一個人' -> '萬一隻有一個人'.
    Single-pass normalization must preserve '萬一只有一個人'.
    """
    from stream_translator_gpt.common import TranslationTask
    from stream_translator_gpt.llm_translator import LLMClient

    client = LLMClient(
        llm_type=LLMClient.LLM_TYPE.GPT,
        model="hy-mt2",
        prompt="翻譯成繁體中文",
        history_size=0,
        proxy=None,
        use_json_result=False,
        provider="openai_compatible",
        model_family="hy_mt2",
        translation_target_language="Traditional Chinese",
        hy_mt2_optimizer_enabled=True,
    )

    def fake_translate(_client, task):
        task.translation = "万一只有一个人"
        _client._validate_hy_mt2_output(task, task.translation)
        _client._ensure_normalized_translation(task)

    client.provider_adapter.translate = fake_translate
    task = TranslationTask(None, (0.0, 1.0))
    task.transcript = "万が一一人だけだったら"
    client.translate(task)
    assert task.translation == "萬一只有一個人"
