"""Automated architecture invariants and regression guards for ASR/VAD/LLM pipeline."""
from __future__ import annotations

import queue
import threading
import time

from stream_translator_gpt.common import TranslationTask
from stream_translator_gpt.llm_translator import ParallelTranslator
from stream_translator_gpt.pipeline_runner import create_provisional_controller
from stream_translator_gpt.translation_policy import (
    TranslationRequest,
    _cached_zh_tw_normalize,
    validate_translation,
)


def test_provisional_controller_busy_gate_blocks_llm_preview_but_keeps_original_preview():
    """When primary translator is busy:
    - provisional_translate must NOT fire a competing LLM preview call,
      while still emitting the immediate original text preview.
    - original_preview requires no LLM and must NOT be blocked at all.
    """
    started = threading.Event()
    release = threading.Event()
    preview_calls = []

    class BlockingClient:
        def translate(self, task):
            started.set()
            release.wait(timeout=5)
            task.translation = "已完成翻譯"

        def translate_preview(self, text):
            preview_calls.append(text)
            return {"translation": "預覽"}

        def close(self):
            pass

    translator = ParallelTranslator(
        llm_client=BlockingClient(),
        timeout=5.0,
        retry_if_translation_fails=False,
        max_concurrency=1,
    )
    translate_events = []
    original_events = []
    primary_queue = queue.SimpleQueue()

    translate_ctrl = create_provisional_controller(
        {"emit_json_events": True, "provisional_translation_mode": "provisional_translate"},
        translator,
        translate_events.append,
        primary_queue=primary_queue,
    )
    original_ctrl = create_provisional_controller(
        {"emit_json_events": True, "provisional_translation_mode": "original_preview"},
        translator,
        original_events.append,
        primary_queue=primary_queue,
    )
    assert translate_ctrl is not None and original_ctrl is not None
    assert translator.is_busy is False

    task = TranslationTask(None, (0.0, 1.0))
    task.transcript = "今日は配信します"
    translator._trigger(task)
    assert started.wait(timeout=2.0)
    try:
        assert translator.is_busy is True

        # provisional_translate: blocks LLM call, still emits original preview.
        accepted_tr = translate_ctrl.submit(task.segment_id, "テスト字幕プレビュー")
        assert accepted_tr is False
        assert translate_ctrl.stats().skipped_busy == 1
        assert len(translate_events) == 1
        assert translate_events[0]["original"] == "テスト字幕プレビュー"
        assert preview_calls == []

        # original_preview: requires no LLM, must NOT be blocked by primary busy.
        accepted_orig = original_ctrl.submit(task.segment_id, "テスト字幕プレビュー")
        assert accepted_orig is True
        assert original_ctrl.stats().skipped_busy == 0
        assert len(original_events) == 1
        assert original_events[0]["original"] == "テスト字幕プレビュー"
    finally:
        release.set()
        deadline = time.monotonic() + 2.0
        while translator.is_busy and time.monotonic() < deadline:
            time.sleep(0.01)
    assert translator.is_busy is False


def test_validate_translation_preserves_simplified_glossary_protection_parity():
    """Differential regression guard: simplified glossary targets must still protect
    normalized Traditional Chinese translations (kana, slash separators, foreign scripts).
    """
    # 1. Simplified target "猫です" normalizes to "貓です" and protects kana in "貓です" / "猫です"
    for out in ("貓です", "猫です"):
        req = TranslationRequest(
            segment_id=1, source_text="こんにちは", glossary={"k": "猫です"},
            target_language="Traditional Chinese",
        )
        assert validate_translation(req, out) == ()

    # 2. Simplified target "猫／狗" normalizes to "貓／狗" and protects slash separator from context echo check
    req_slash = TranslationRequest(
        segment_id=2, source_text="はい", previous_sources=("前の文",),
        glossary={"k": "猫／狗"}, target_language="Traditional Chinese",
    )
    assert validate_translation(req_slash, "這是很可愛又很友善的小貓／狗") == ()

    # 3. Foreign script char in glossary target remains allowed
    req_foreign = TranslationRequest(
        segment_id=3, source_text="こんにちは", glossary={"k": "小한"},
        target_language="Traditional Chinese",
    )
    assert validate_translation(req_foreign, "這是한") == ()


def test_validate_translation_caches_default_opencc_normalization():
    """Ensure repeated validations against a large glossary hit the normalization cache."""
    glossary = {f"用語{i:04d}": f"術語{i:04d}" for i in range(500)}
    glossary["星街すいせい"] = "星街彗星"
    req = TranslationRequest(
        segment_id=1,
        source_text="今日は星街すいせいと一緒に配信します！",
        glossary=glossary,
        target_language="Traditional Chinese",
    )
    _cached_zh_tw_normalize.cache_clear()
    assert validate_translation(req, "今天要跟星街彗星一起直播！") == ()
    misses_after_first = _cached_zh_tw_normalize.cache_info().misses
    for _ in range(10):
        assert validate_translation(req, "今天要跟星街彗星一起直播！") == ()
    misses_after_repeat = _cached_zh_tw_normalize.cache_info().misses
    assert misses_after_repeat == misses_after_first
