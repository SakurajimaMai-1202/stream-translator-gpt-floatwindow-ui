import queue
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from stream_translator_gpt.common import TranslationTask
from stream_translator_gpt.ja_punctuator import (
    JA_PUNCT_ENV_VAR, REQUIRED_FILES, JapanesePunctuator, needs_japanese_punctuation,
)
from stream_translator_gpt.subtitle_segmenter import (
    SubtitleSegmenter, is_japanese_filler_hallucination, model_emits_punctuation,
)


HAAS = "oboroge0/Haas-ja-v1.0-onnx-quantized"
MIXED = "はいこちら ami tour です"


@pytest.mark.parametrize(("model", "expected"), [
    (HAAS, False), (" nvidia/parakeet-tdt_ctc-0.6b-ja ", False),
    ("grider-transwithai/parakeet-ctc-1.1b-ja", False),
    ("nvidia/parakeet-tdt-0.6b-v3", True), ("iic/SenseVoiceSmall", True),
    ("Qwen/Qwen3-ASR-1.7B", True), ("openai/whisper-large-v3", True), (None, True),
])
def test_model_policy(model, expected):
    assert model_emits_punctuation(model) is expected


def task(text, boundary=None, start=0):
    result = TranslationTask(np.zeros(512, dtype=np.float32), (start, start + 1))
    result.transcript = result.raw_transcript = text
    result.audio_boundary = boundary
    return result


def run_loop(segmenter, *tasks):
    incoming = Mock()
    incoming.get.side_effect = [*tasks, None]
    outgoing = queue.SimpleQueue()
    segmenter.loop(incoming, outgoing)
    results = list(iter(outgoing.get_nowait, None))
    waits = [call.kwargs["timeout"] for call in incoming.get.call_args_list if "timeout" in call.kwargs]
    return results, waits


@pytest.mark.parametrize("boundary", ["speech_end", None])
def test_natural_boundary_emits_without_timed_read(boundary):
    first = task("始めます", boundary)
    assert run_loop(SubtitleSegmenter(emits_punctuation=False), first) == ([first], [])


@pytest.mark.parametrize(("text", "boundary"), [
    ("話します", "max_length"), ("そうだけど", None), ("今から", None),
    ("聞いて", "speech_end"), ("そう言って", None),
])
def test_incomplete_fragments_wait_then_merge(text, boundary):
    first = task(text, boundary)
    results, waits = run_loop(SubtitleSegmenter(emits_punctuation=False), first, task("次です", start=1))
    assert results == [first]
    assert len(waits) == 1
    assert first.transcript == text + ("次です" if boundary == "max_length" else "、次です")
    assert first.raw_transcript == text + "次です"


def test_punctuator_restores_merged_fragments():
    restorer = Mock()
    restorer.restore.return_value = "今日は晴れなので、散歩しましょう。"
    segmenter = SubtitleSegmenter(emits_punctuation=False, punctuator=restorer)
    results, _ = run_loop(segmenter, task("今日は晴れなので"), task("散歩しましょう", start=1))
    restorer.restore.assert_called_once_with("今日は晴れなので散歩しましょう")
    assert [item.transcript for item in results] == [restorer.restore.return_value]


def test_default_segmenter_still_waits_for_punctuation():
    first = task("聞いて")
    second = task("ください。", start=1)
    assert not SubtitleSegmenter._is_complete(first)
    assert SubtitleSegmenter._is_complete(second)
    results, waits = run_loop(SubtitleSegmenter(), first, second)
    assert results == [first] and len(waits) == 1
    assert first.transcript == "聞いてください。"


@pytest.mark.parametrize("text", ["アハハハ", "ククク", "ふふふ", "ははは。", "はぁ", "8", "8。", "8 x", "８!", "。、",
                                  "ｱﾊﾊﾊ", "アハハッ", "アハハ、アハハ", "ははっ", "ふふっ", "アッハッハ"])
def test_short_fillers(text):
    assert is_japanese_filler_hallucination(text, 2.2)
    assert not is_japanese_filler_hallucination(text, 2.21)


@pytest.mark.parametrize("text", ["3セット", "5年", "100円", "2時", "1つ", "50%", "2026", "はい", "ありがとう", "おはよう",
                                  "3.5", "0.5", "1、2", "1,2", "3D", "4K", "5G", "はは"])
def test_valid_short_speech(text):
    assert not is_japanese_filler_hallucination(text, 1)


def test_guard_checks_deduplicated_text_before_restoration():
    restorer = Mock()
    restorer.restore.return_value = "おはよう。"
    segmenter = SubtitleSegmenter(emits_punctuation=False, filler_guard_enabled=True, punctuator=restorer)
    first = task("おはよう")
    results, _ = run_loop(segmenter, first, task("おはよう８!", start=1))
    assert results == [first]
    assert first.transcript == "おはよう。"
    restorer.restore.assert_called_once_with("おはよう")


@pytest.mark.parametrize(("text", "expected"), [
    ("", False), ("hello there everyone", False), ("はい          そう", False), ("今日は晴れなので、散歩しましょう", True),
    ("今日はいい天気ですね。散歩しましょう。", False), (MIXED, True),
    ("あ" * 46 + "。", False), ("あ" * 47 + "。", True), ("あ" * 47 + "、続く", True),
])
def test_restoration_policy(text, expected):
    assert needs_japanese_punctuation(text) is expected


@pytest.fixture
def model_dir(tmp_path):
    for name in REQUIRED_FILES:
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    return tmp_path


def test_factory_resolves_environment_and_overrides(model_dir, monkeypatch):
    from stream_translator_gpt.pipeline_runner import create_subtitle_segmenter

    monkeypatch.setenv(JA_PUNCT_ENV_VAR, str(model_dir))
    options = dict(use_nemo_asr=True, nemo_asr_model=HAAS, model="whisper")
    assert create_subtitle_segmenter(options).punctuator is None
    options["ja_punct_enabled"] = True
    segmenter = create_subtitle_segmenter(options)
    assert not segmenter.emits_punctuation and segmenter.filler_guard_enabled
    assert isinstance(segmenter.punctuator, JapanesePunctuator)
    assert segmenter.punctuator.model_dir == model_dir
    overridden = create_subtitle_segmenter(dict(options, asr_emits_punctuation=True))
    assert overridden.emits_punctuation and not overridden.filler_guard_enabled
    assert overridden.punctuator is None
    disabled = create_subtitle_segmenter(dict(model="whisper", asr_no_punctuation=True,
                                              ja_punct_enabled=False, disable_ja_filler_guard=True))
    assert not disabled.emits_punctuation and not disabled.filler_guard_enabled and disabled.punctuator is None


@pytest.mark.parametrize(("threshold", "expected"), [
    (0.8, "はいこちら ami tour です。"), (0.3, "はいこちら、 ami？ tour！ です。"),
])
def test_model_offsets_and_gates(model_dir, monkeypatch, threshold, expected):
    session = Mock()
    session.get_inputs.return_value = [SimpleNamespace(name="input_ids")]
    logits = np.zeros((1, 6, 5))
    for position, label in enumerate([4, 1, 3, 4, 2, 4]):
        logits[0, position, label] = 1
    session.run.return_value = [logits]
    runtime = Mock()
    runtime.InferenceSession.return_value = session
    tokenizer = Mock()
    tokenizer.encode.return_value = SimpleNamespace(
        ids=list(range(6)), type_ids=[0] * 6, attention_mask=[1] * 6,
        offsets=[(0, 0), (0, 5), (6, 9), (10, 14), (15, 17), (0, 0)],
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", runtime)
    factory = Mock()
    factory.from_file.return_value = tokenizer
    monkeypatch.setitem(sys.modules, "tokenizers", SimpleNamespace(Tokenizer=factory))
    punctuator = JapanesePunctuator(model_dir, comma_threshold=threshold, question_threshold=threshold,
                                    exclaim_threshold=threshold)
    assert punctuator.restore("はい") == "はい"
    runtime.InferenceSession.assert_not_called()
    assert punctuator.restore(MIXED) == expected
    tokenizer.encode.assert_called_once_with(MIXED)


def test_missing_model_warns_once(tmp_path, capsys):
    punctuator = JapanesePunctuator(tmp_path)
    assert punctuator.restore(MIXED) == punctuator.restore(MIXED) == MIXED
    assert capsys.readouterr().err.count("[JapanesePunctuator]") == 1


def test_inference_failure_returns_original(capsys):
    punctuator = JapanesePunctuator()
    punctuator._session = Mock()
    punctuator._session.get_inputs.return_value = []
    punctuator._session.run.side_effect = RuntimeError("inference failed")
    punctuator._tokenizer = Mock()
    punctuator._tokenizer.encode.return_value = SimpleNamespace(ids=[], offsets=[], type_ids=[], attention_mask=[])
    text = "今日は晴れ" * 10 + "、次です"
    assert punctuator.restore(text) == punctuator.restore(text) == text
    assert punctuator._session.run.call_count == 2
    assert capsys.readouterr().err.count("[WARNING]") == 1
    punctuator._session.run.side_effect = None
    punctuator._session.run.return_value = [[[]]]
    assert punctuator.restore(text) == text.replace("、", "")


def test_oversized_encoding_skips_inference():
    punctuator = JapanesePunctuator()
    punctuator._session = Mock()
    punctuator._tokenizer = Mock()
    punctuator._tokenizer.encode.return_value = SimpleNamespace(ids=[1] * 513)
    assert punctuator.restore(MIXED) == MIXED
    punctuator._session.get_inputs.assert_not_called()


def test_unknown_label_and_overlapping_offsets():
    punctuator = JapanesePunctuator()
    punctuator._session = Mock()
    punctuator._session.get_inputs.return_value = []
    punctuator._session.run.return_value = [np.array([[[0, 9], [9, 0], [9, 0]]])]
    punctuator._labels = {0: "。", 1: "LABEL_1"}
    punctuator._tokenizer = Mock()
    punctuator._tokenizer.encode.return_value = SimpleNamespace(
        ids=[1, 2, 3], type_ids=[0] * 3, attention_mask=[1] * 3, offsets=[(0, 5), (3, 4), (5, len(MIXED))],
    )
    assert punctuator.restore(MIXED) == MIXED + "。"
