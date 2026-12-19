from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from stream_translator_gpt.common import TranslationTask, SAMPLE_RATE
from stream_translator_gpt.sherpa_onnx_transcriber import SherpaOnnxTranscriber


def task(a, duration=1.0):
    return TranslationTask(np.ones(round(duration * SAMPLE_RATE), np.float32), (a, a + duration))


@pytest.fixture
def asr(monkeypatch, request):
    monkeypatch.setenv("STREAM_TRANSLATOR_HAAS_P4T", getattr(request, "param", "adjacent"))
    monkeypatch.setattr("stream_translator_gpt.sherpa_onnx_transcriber.resolve_sherpa_model_dir",
                        lambda *args: None)
    monkeypatch.setattr(SherpaOnnxTranscriber, "_create_recognizer", lambda *args: None)
    model = SherpaOnnxTranscriber("third-intelligence/Haas-ja-v1.5", num_threads=1, sherpa_module=object())
    model._decode_stream = Mock(return_value=SimpleNamespace(text="先", tokens=["先"]))
    return model


def test_p4t_limits_context_and_strips_prior_tokens(asr):
    first = task(0, 7)
    asr._transcribe_task(first, None)
    first.audio[:] = 0
    asr._decode_stream.return_value = SimpleNamespace(
        tokens=["先", "、", "<0xE3>", "<0x81>", "<0x82>"], timestamps=[1, 4, 4, 4, 4])
    current = task(7.1)
    text, tokens = asr._transcribe_task(current, None)
    assert text == "あ" and "先" not in tokens
    combined = asr._decode_stream.call_args.args[0]
    assert combined.size == 5 * SAMPLE_RATE and combined.min() == 1
    assert current.time_range == (7.1, 8.1)
    assert asr._previous_audio.size == SAMPLE_RATE


@pytest.mark.parametrize("why", ["gap", "reset", "overlap", "disable", "short", "reuse", "off", "other"])
def test_no_stale_or_duplicate_audio(asr, why):
    asr._transcribe_task(task(0, 0.3 if why == "short" else 1), None)
    t = task(1.2 if why == "gap" else 0.3 if why == "short" else 1)
    if why == "reset":
        t.reset_context = True
    elif why == "overlap":
        t.audio_overlap_ms = 250
    elif why == "disable":
        asr.disable_transcription_context = True
    elif why == "reuse":
        asr.prepare_for_reuse()
    elif why == "off":
        asr._context_gap = None
    elif why == "other":
        asr.spec = SimpleNamespace(family="nemo_transducer")
    asr._transcribe_task(t, None)
    assert asr._decode_stream.call_count == 2
    assert asr._decode_stream.call_args.args[0].size == SAMPLE_RATE
    if why in {"off", "disable", "other"}:
        assert asr._previous_audio is None


@pytest.mark.parametrize("times", [[], [0], [1, 0], [0, float("nan")], [0, 3], None])
def test_invalid_timestamps_fall_back_to_current_only(asr, times):
    asr._context_gap = 1
    asr._transcribe_task(task(0), None)
    asr._decode_stream.side_effect = [
        SimpleNamespace(text="先今", tokens=["先", "今"], timestamps=times),
        SimpleNamespace(text="今", tokens=["今"]),
    ]
    assert asr._transcribe_task(task(2), None) == ("今", ["今"])
    assert asr._decode_stream.call_count == 3
    assert asr._decode_stream.call_args.args[0].size == SAMPLE_RATE


def test_p4t_loop_emits_only_current_text_and_clears_on_reconnect(asr):
    import queue

    asr._decode_stream.side_effect = [
        SimpleNamespace(text="前の言葉", tokens=["前", "の", "言葉"]),
        SimpleNamespace(text="前の言葉、次の話", tokens=["前", "の", "言葉", "、", "次", "の", "話"],
                        timestamps=[0, 0.2, 0.4, 1, 1.1, 1.2, 1.4]),
        SimpleNamespace(text="再開", tokens=["再", "開"]),
    ]
    incoming, outgoing = queue.SimpleQueue(), queue.SimpleQueue()
    segments = [task(i) for i in range(3)]
    segments[-1].reset_context = True
    for item in [*segments, None]:
        incoming.put(item)
    asr.loop(incoming, outgoing)
    assert [item.transcript for item in iter(outgoing.get, None)] == ["前の言葉", "次の話", "再開"]
    assert [len(call.args[0]) for call in asr._decode_stream.call_args_list] == [
        SAMPLE_RATE, 2 * SAMPLE_RATE, SAMPLE_RATE,
    ]
    assert all(item.audio is None for item in segments)


def test_p4t_allows_small_frame_padding_timestamp(asr):
    asr._transcribe_task(task(0), None)
    asr._decode_stream.return_value = SimpleNamespace(
        text="先今", tokens=["先", "今"], timestamps=[0.5, 2.04])
    assert asr._transcribe_task(task(1), None) == ("今", ["今"])
    assert asr._decode_stream.call_count == 2


@pytest.mark.parametrize(("tokens", "expected"), [
    (["先", "、", "「", "本当？", "」"], "「本当？」"),
    (["先", "。", "（", "笑", "）"], "（笑）"),
])
def test_p4t_keeps_opening_punctuation_and_strips_boundary_marks(asr, tokens, expected):
    asr._transcribe_task(task(0), None)
    asr._decode_stream.return_value = SimpleNamespace(
        tokens=tokens, timestamps=[0.5, 1.0, 1.1, 1.2, 1.3])
    text, _ = asr._transcribe_task(task(1), None)
    assert text == expected


def test_all_tokens_before_cut_fall_back_to_current_only(asr):
    asr._transcribe_task(task(0), None)
    asr._decode_stream.side_effect = [
        SimpleNamespace(text="先今", tokens=["先", "今"], timestamps=[0.2, 0.8]),
        SimpleNamespace(text="今", tokens=["今"]),
    ]
    assert asr._transcribe_task(task(1), None) == ("今", ["今"])
    assert asr._decode_stream.call_count == 3
    assert asr._decode_stream.call_args.args[0].size == SAMPLE_RATE


def test_p4t_skips_context_when_samples_exceed_time_range(asr):
    asr._transcribe_task(task(0), None)
    oversized = TranslationTask(np.ones(SAMPLE_RATE + 161, np.float32), (1.0, 2.0))
    asr._transcribe_task(oversized, None)
    assert asr._decode_stream.call_count == 2
    assert asr._decode_stream.call_args.args[0].size == SAMPLE_RATE + 161


@pytest.mark.parametrize(("asr", "expected"), [
    (" FULL ", 1.0),
    ("duo", 0.1),
    ("", 0.1),
    ("off", None),
], indirect=["asr"])
def test_p4t_env_mode_parsing(asr, expected):
    assert asr._context_gap == expected
