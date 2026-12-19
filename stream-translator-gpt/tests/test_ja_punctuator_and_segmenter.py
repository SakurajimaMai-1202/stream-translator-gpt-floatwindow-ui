import queue
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from stream_translator_gpt.common import ObservableTaskQueue, TranslationTask
from stream_translator_gpt.ja_punctuator import (
    JA_PUNCT_ENV_VAR, REQUIRED_FILES, JapanesePunctuator, default_ja_punct_threads,
    needs_japanese_punctuation, should_preload_ja_punct,
)
from stream_translator_gpt.subtitle_segmenter import (
    SubtitleSegmenter, is_japanese_filler_hallucination, model_emits_punctuation,
)


HAAS = "third-intelligence/Haas-ja-v1.5"
MIXED = "はいこちら ami tour です"


@pytest.mark.parametrize(("model", "expected"), [
    ("CohereLabs/cohere-transcribe-2.0", True),
    ("CohereLabs/cohere-transcribe-2.0-nano", True),
    (HAAS, True), (" " + HAAS + " ", True),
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


def test_idle_skips_timed_read_and_counts_reason():
    segmenter = SubtitleSegmenter(activity=ObservableTaskQueue(), assembler_wait_ms=200)
    first = task("まだ途中")
    assert run_loop(segmenter, first) == ([first], [])
    assert "idle(count=1," in segmenter.stats_summary()


@pytest.mark.parametrize("state", ["queued", "in_flight", "speech", "absent", "disabled", "equal", "long"])
def test_wait_preserved_when_idle_shortcut_unavailable(state):
    activity = ObservableTaskQueue()
    if state in ("queued", "in_flight"):
        activity.put(task("続き"))
        if state == "in_flight":
            activity.get_nowait()
    if state == "speech":
        activity.set_speech_pending(True)
    segmenter = SubtitleSegmenter(
        activity=None if state == "absent" else activity,
        assembler_skip_idle_wait=state != "disabled",
        assembler_wait_ms={"equal": 900, "long": 901}.get(state, 200),
    )
    first = task("まだ。", "adaptive_pause")
    results, waits = run_loop(segmenter, first, task("続きです。", start=1))
    assert results == [first] and len(waits) == 1 and waits[0] > 0
    assert first.transcript.endswith("続きです。")
    if state == "in_flight":
        activity.finish_asr()
        assert activity.is_idle()


@pytest.mark.parametrize("options,wait_ms,queued,skip", [
    ({}, 200, False, True),
    ({}, 317, False, True),
    ({}, 318, False, False),  # 450 - 100 - 32
    ({"device_recording_interval": 0.25}, 200, False, False),
    ({"url": "loopback"}, 200, False, True),
    ({"url": "file.wav", "loopback": True}, 200, False, True),
    ({"url": "process_audio"}, 200, False, True),
    ({"url": "process_audio"}, 317, False, True),
    ({"url": "process_audio"}, 318, False, False),
    ({"url": "https://example.com/live"}, 200, False, False),
    ({"url": "file.wav"}, 200, False, False),
    ({"url": "file.wav", "realtime_processing": True}, 200, False, True),
    ({"url": "https://example.com/live", "realtime_processing": True}, 200, False, True),
    ({"prefix_retention_length": 0.8}, 147, False, True),
    ({"prefix_retention_length": 0.8}, 148, False, False),  # (8 + 20) * 10 - 100 - 32
    ({"slicing_mode": "legacy"}, 100, False, False),
    ({"disable_vad": True}, 100, False, False),
    ({}, 100, True, False),
])
def test_pipeline_idle_wait_bound(options, wait_ms, queued, skip):
    from stream_translator_gpt.common import AudioSourceQueue
    from stream_translator_gpt.pipeline_runner import create_subtitle_segmenter

    source = AudioSourceQueue()
    if queued:
        source.put(np.zeros(512, dtype=np.float32))
    segmenter = create_subtitle_segmenter(dict(
        url="device", slicing_mode="omnivad_native", min_audio_length=0.7, prefix_retention_length=0.25,
        omnivad_min_silence_frame=20, subtitle_assembler_wait_ms=wait_ms,
        asr_emits_punctuation=True,
    ) | options)
    segmenter.activity = ObservableTaskQueue(audio_source=source)
    _, waits = run_loop(segmenter, task("まだ途中"))
    assert len(waits) == (0 if skip else 1)


def test_asr_exception_releases_in_flight():
    from stream_translator_gpt.audio_transcriber import AudioTranscriber

    activity = ObservableTaskQueue()

    class FailingTranscriber(AudioTranscriber):
        def transcribe(self, audio, initial_prompt=None):
            assert not activity.is_idle()
            raise RuntimeError("ASR failed")

    activity.put(task(""))
    with pytest.raises(RuntimeError, match="ASR failed"):
        FailingTranscriber().loop(activity, queue.SimpleQueue())
    assert activity.is_idle()


def test_completed_asr_result_is_merged_even_if_upstream_idle():
    from stream_translator_gpt.audio_transcriber import AudioTranscriber

    class CompletedTranscriber(AudioTranscriber):
        def transcribe(self, audio, initial_prompt=None):
            return "続きです。", []

    activity = ObservableTaskQueue()
    incoming, outgoing = queue.SimpleQueue(), queue.SimpleQueue()
    first = task("まだ")
    incoming.put(first)
    activity.put(task("", start=1))
    activity.put(None)
    CompletedTranscriber().loop(activity, incoming)
    assert activity.is_idle()
    SubtitleSegmenter(activity=activity).loop(incoming, outgoing)
    assert outgoing.get_nowait().transcript == "まだ続きです。"
    assert outgoing.get_nowait() is None


def run_loop(segmenter, *tasks):
    incoming = Mock()
    incoming.get.side_effect = [*tasks, None]
    incoming.empty.return_value = True  # Simulate each later result arriving during get().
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
    ("話します", "adaptive_pause"), ("話します", "max_length"), ("そうだけど", None), ("今から", None),
    ("聞いて", "speech_end"), ("そう言って", None),
])
def test_incomplete_fragments_wait_then_merge(text, boundary):
    first = task(text, boundary)
    results, waits = run_loop(SubtitleSegmenter(emits_punctuation=False), first, task("次です", start=1))
    assert results == [first]
    assert len(waits) == 1
    assert first.transcript == text + ("次です" if boundary in ("max_length", "adaptive_pause") else "、次です")
    assert first.raw_transcript == text + "次です"


def test_assembler_wait_stats(monkeypatch, capsys):
    from stream_translator_gpt import subtitle_segmenter

    first = task("First fragment", "max_length")
    first.latency_trace.assembler_received_at = 0.75
    complete = task("Already complete.", start=2)
    complete.latency_trace.assembler_received_at = 0.875
    timed_out = task("Timed out", "max_length", start=3)
    timed_out.latency_trace.assembler_received_at = 0.5
    unfinished = task("End of stream", "max_length", start=4)
    monkeypatch.setattr(subtitle_segmenter, "time", SimpleNamespace(perf_counter=lambda: 1.0))

    segmenter = SubtitleSegmenter(emits_punctuation=False)
    results, _ = run_loop(
        segmenter, first, task("continues", "max_length", start=1),
        task("ends", start=2), complete, timed_out, queue.Empty, unfinished,
    )

    assert results == [first, complete, timed_out, unfinished]
    summary = segmenter.stats_summary()
    assert "complete(count=2, total_wait_ms=375.0, max_wait_ms=250.0, successful_merges=2)" in summary
    assert "timeout(count=1, total_wait_ms=500.0, max_wait_ms=500.0, successful_merges=0)" in summary
    assert "end_of_stream(count=1, total_wait_ms=0.0, max_wait_ms=0.0, successful_merges=0)" in summary
    captured = capsys.readouterr()
    assert "[Assembler] wait summary" not in captured.out
    summaries = [line for line in captured.err.splitlines() if "[Assembler] wait summary" in line]
    assert summaries == [f"[INFO] {summary}"]


def test_assembler_wait_summary_is_periodic_and_logged_on_failure(capsys):
    segmenter = SubtitleSegmenter(emits_punctuation=False)
    incoming = Mock()
    incoming.get.side_effect = [
        *(task(f"Complete number {index}.", start=index * 10) for index in range(301)),
        RuntimeError("input failed"),
    ]
    outgoing = queue.SimpleQueue()

    with pytest.raises(RuntimeError, match="input failed"):
        segmenter.loop(incoming, outgoing)

    assert outgoing.qsize() == 301
    summaries = [
        line for line in capsys.readouterr().err.splitlines()
        if line.startswith("[INFO] [Assembler] wait summary")
    ]
    periodic, final = summaries
    assert "complete(count=300," in periodic
    assert periodic.endswith(" (periodic)")
    assert final == f"[INFO] {segmenter.stats_summary()}"
    assert "complete(count=301," in final


def test_punctuator_restores_merged_fragments(capsys):
    restorer = Mock()
    restorer.restore.return_value = "今日は晴れなので、散歩しましょう。"
    segmenter = SubtitleSegmenter(emits_punctuation=False, punctuator=restorer)
    results, _ = run_loop(segmenter, task("今日は晴れなので"), task("散歩しましょう", start=1))
    restorer.restore.assert_called_once_with("今日は晴れなので散歩しましょう")
    assert [item.transcript for item in results] == [restorer.restore.return_value]
    emitted, = (line for line in capsys.readouterr().err.splitlines() if line.startswith("[Assembler] trace="))
    assert float(emitted.split(" punct_ms=")[1]) >= 0


def test_default_segmenter_still_waits_for_punctuation(capsys):
    first = task("聞いて")
    second = task("ください。", start=1)
    assert not SubtitleSegmenter._is_complete(first)
    assert SubtitleSegmenter._is_complete(second)
    results, waits = run_loop(SubtitleSegmenter(), first, second)
    assert results == [first] and len(waits) == 1
    assert first.transcript == "聞いてください。"
    assert "punct_ms=" not in capsys.readouterr().err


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
    second = task("おはよう８!", start=1)
    second.audio_overlap_ms = 100
    results, _ = run_loop(segmenter, first, second)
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


@pytest.mark.parametrize(("cpu_count", "expected"), [
    (1, 1), (2, 1), (4, 1), (6, 2), (8, 2), (12, 2), (32, 2),
])
def test_default_ja_punct_threads(cpu_count, expected):
    assert default_ja_punct_threads(cpu_count) == expected


@pytest.mark.parametrize(("cpu_count", "expected"), [
    (2, False), (4, False), (5, False), (6, True), (8, True), (16, True),
])
def test_should_preload_ja_punct(cpu_count, expected):
    assert should_preload_ja_punct(cpu_count) is expected


@pytest.fixture
def mock_runtime(monkeypatch):
    runtime = Mock()
    monkeypatch.setitem(sys.modules, "onnxruntime", runtime)
    monkeypatch.setitem(sys.modules, "tokenizers", SimpleNamespace(Tokenizer=Mock()))
    return runtime


def test_load_configures_session_and_logs_once(model_dir, mock_runtime, capsys):
    punctuator = JapanesePunctuator(model_dir, intra_op_num_threads=3)
    assert punctuator.load() is True
    assert punctuator.load() is True
    mock_runtime.InferenceSession.assert_called_once()
    options = mock_runtime.InferenceSession.call_args.kwargs["sess_options"]
    assert options.intra_op_num_threads == 3
    assert options.inter_op_num_threads == 1
    options.add_session_config_entry.assert_called_once_with("session.intra_op.allow_spinning", "0")
    line, = capsys.readouterr().err.splitlines()
    prefix = "[INFO] [Punctuator] loaded hayamimi-punct-ja-4class (threads=3) in "
    assert line.startswith(prefix) and line.endswith("ms")
    assert float(line[len(prefix):-2]) >= 0


def test_concurrent_load_creates_one_session(model_dir, mock_runtime):
    punctuator = JapanesePunctuator(model_dir)
    ready = threading.Barrier(2)
    creating_session = threading.Event()
    finish_session = threading.Event()

    def create_session(*args, **kwargs):
        creating_session.set()
        assert finish_session.wait(timeout=5)
        return Mock()

    def load():
        ready.wait(timeout=5)
        return punctuator.load()

    mock_runtime.InferenceSession.side_effect = create_session
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(load)
        second = pool.submit(load)
        try:
            assert creating_session.wait(timeout=5)
            assert not first.done() and not second.done()
        finally:
            finish_session.set()
        assert first.result(timeout=5) is True
        assert second.result(timeout=5) is True
    mock_runtime.InferenceSession.assert_called_once()


def test_start_preload_loads_in_background_once(model_dir, mock_runtime, monkeypatch):
    punctuator = JapanesePunctuator(model_dir)
    began = threading.Event()
    workers = []
    load = punctuator.load

    def background_load():
        workers.append(threading.current_thread())
        began.set()
        return load()

    monkeypatch.setattr(punctuator, "load", background_load)
    assert punctuator.start_preload() is True
    assert punctuator.start_preload() is False
    assert began.wait(timeout=5)
    worker, = workers
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert worker is not threading.current_thread()
    assert worker.name == "ja-punct-preload" and worker.daemon
    mock_runtime.InferenceSession.assert_called_once()
    assert punctuator.start_preload() is False


def test_factory_resolves_environment_and_overrides(model_dir, monkeypatch):
    from stream_translator_gpt import pipeline_runner

    create_subtitle_segmenter = pipeline_runner.create_subtitle_segmenter
    monkeypatch.setattr(pipeline_runner, "should_preload_ja_punct", lambda: False)
    monkeypatch.setenv(JA_PUNCT_ENV_VAR, str(model_dir))
    options = dict(use_nemo_asr=True, nemo_asr_model=HAAS, model="whisper")
    assert create_subtitle_segmenter(options).punctuator is None
    options["ja_punct_enabled"] = True
    haas = create_subtitle_segmenter(options)
    assert haas.emits_punctuation and not haas.filler_guard_enabled and haas.punctuator is None
    options["asr_emits_punctuation"] = False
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


@pytest.mark.parametrize("preload", [False, True])
def test_factory_preloads_only_when_cpu_policy_allows(model_dir, monkeypatch, preload):
    from stream_translator_gpt import pipeline_runner

    start_preload = Mock()
    monkeypatch.setattr(pipeline_runner, "should_preload_ja_punct", lambda: preload)
    monkeypatch.setattr(JapanesePunctuator, "start_preload", start_preload)
    segmenter = pipeline_runner.create_subtitle_segmenter(dict(
        model="test", asr_no_punctuation=True, ja_punct_enabled=True, ja_punct_model_dir=str(model_dir),
    ))
    assert isinstance(segmenter.punctuator, JapanesePunctuator)
    if preload:
        start_preload.assert_called_once_with()
    else:
        start_preload.assert_not_called()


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
