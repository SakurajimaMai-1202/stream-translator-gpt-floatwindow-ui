import queue
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from stream_translator_gpt import asr_postprocessor as post
from stream_translator_gpt import subtitle_segmenter as segment
from stream_translator_gpt.common import TranslationTask


def task(text, start=0, overlap=0, reset=False):
    item = TranslationTask(None, (start, start + 1))
    item.raw_transcript = item.transcript = text
    item.audio_overlap_ms = overlap
    item.reset_context = reset
    return item


def run(worker, *items):
    incoming, outgoing = queue.SimpleQueue(), queue.SimpleQueue()
    for item in (*items, None):
        incoming.put(item)
    worker.loop(incoming, outgoing)
    return list(iter(outgoing.get_nowait, None))


def test_segment_drops_and_repeated_line(monkeypatch):
    stats = post.DropStats()
    monkeypatch.setattr(segment, "asr_drops", stats)
    worker = segment.SubtitleSegmenter(assembler_enabled=False, filler_guard_enabled=True)
    first, second = task("おはよう"), task("おはよう", 1)
    assert run(worker, first, second, task("おはよう", 2, 100),
               task("。"), task(""), task("あー")) == [first, second]
    assert stats.counts == dict(overlap=1, punctuation=1, empty_segment=1, filler=1)


def test_reset_flushes_even_if_overlap_marked():
    worker = segment.SubtitleSegmenter(assembler_enabled=True, assembler_wait_ms=500)
    first, second = task("おはよう"), task("おはよう", 1, 100, True)
    assert run(worker, first, second) == [first, second]
    assert first.transcript == second.transcript == "おはよう"


@pytest.mark.parametrize("scenario", ["no_pending", "dropped", "merged"])
def test_reset_ordering(scenario):
    worker = segment.SubtitleSegmenter(assembler_enabled=True, assembler_wait_ms=500)
    first, second = task("first"), task("second", 1)
    reset = task("" if scenario == "dropped" else "reset", 2, 100, True)
    events = Mock()
    events.attach_mock(Mock(wraps=worker._emit), "emit")
    events.attach_mock(Mock(wraps=worker._prepare), "prepare")
    worker._emit, worker._prepare = events.emit, events.prepare

    if scenario == "no_pending":
        assert run(worker, reset) == [reset]
        assert [call[0] for call in events.mock_calls] == ["prepare", "emit"]
    elif scenario == "dropped":
        assert run(worker, first, reset) == [first]
        assert [call[0] for call in events.mock_calls] == ["prepare", "emit", "prepare"]
        assert events.emit.call_args.args[2] == "reset_context"
    else:
        merged, emitted_reset = run(worker, first, second, reset)
        assert merged.time_range == (0, 2)
        assert emitted_reset is reset
        assert [call[0] for call in events.mock_calls] == ["prepare", "prepare", "emit", "prepare", "emit"]
        assert events.emit.call_args_list[0].args[2] == "reset_context"


@pytest.mark.parametrize("decode_first", [True, False])
def test_merge_mixed_decode_traces(decode_first):
    from stream_translator_gpt.audio_transcriber import _DecodeTrace
    from stream_translator_gpt.common import LatencyTrace

    base, decode = LatencyTrace(), _DecodeTrace(asr_decode_ms=20)
    first, second = (decode, base) if decode_first else (base, decode)
    first.merge(second)
    assert first.metrics()["asr_decode_ms"] == 20
    first.merge(_DecodeTrace(asr_decode_ms=5))
    assert first.metrics()["asr_decode_ms"] == 25


def test_drop_report(monkeypatch, capsys):
    timer = Mock()
    monkeypatch.setattr(post.threading, "Timer", timer)
    stats = post.DropStats()
    stats.record("repeat")
    stats.record("repeat")
    timer.assert_called_once_with(60, stats._report)
    stats.flush()
    stats.flush()
    err = capsys.readouterr().err
    assert err.count("[DEBUG]") == 1
    assert err.count("[INFO] ASR drops last 60s: repeat=2") == 1


def test_invalid_rules_warn_and_keep_valid(capsys):
    post.ASRTermCorrector("{")
    assert "[WARNING] ASR rules rejected=1" in capsys.readouterr().err
    corrector = post.ASRTermCorrector([None, {"canonical": " "}, {"canonical": "name", "aliases": ["word"]}])
    assert corrector.apply("word") == "name"
    assert "[WARNING] ASR rules rejected=2" in capsys.readouterr().err


def test_worker_batches_and_closes(monkeypatch, capsys):
    write = Mock()
    monkeypatch.setattr(post, "_write_candidate_summary", write)
    monkeypatch.setattr(post, "observe_asr_correction_candidate", Mock(side_effect=[ValueError(), 1, 2]))
    worker = post.CandidateLearningWorker(None)
    for text in ("bad", "one", "two"):
        worker.submit(text)
    worker.flush()
    write.assert_not_called()
    worker.close()
    worker.close()
    assert not worker._thread.is_alive()
    write.assert_called_once_with()
    assert worker.suggestions_written == 3
    assert "[WARNING]" in capsys.readouterr().err


def test_transcriber_drops_and_delayed_reset(monkeypatch):
    from stream_translator_gpt import audio_transcriber as audio

    stats = post.DropStats()
    monkeypatch.setattr(audio, "asr_drops", stats)
    outputs = iter(["prompt", "repeat me", "repeat me", "", "bad", "next"])

    class Fake(audio.AudioTranscriber):
        suppress_consecutive_duplicates = True

        def transcribe(self, audio, initial_prompt=None):
            return next(outputs), None

    def convert(text, language):
        if text == "bad":
            raise ValueError()
        return text

    monkeypatch.setattr(audio, "normalize_chinese_script", convert)
    items = [task("", n, reset=n == 3) for n in range(6)]
    assert run(Fake(transcription_initial_prompt="prompt"), *items) == [items[1], items[5]]
    assert items[5].reset_context
    assert stats.counts == dict(echo=1, repeat=1, empty_after_filter=1, script_conversion=1)


def test_sherpa_decode_metrics(monkeypatch):
    from stream_translator_gpt import sherpa_onnx_transcriber as sherpa

    class Fake(sherpa.SherpaOnnxTranscriber):
        def __init__(self):
            sherpa.AudioTranscriber.__init__(self)
            self.spec = SimpleNamespace(family="fake")
            self.recognizer = Mock()
            self.recognizer.create_stream.return_value.result = SimpleNamespace(text="hello", tokens=[])

    monkeypatch.setattr(sherpa, "time", SimpleNamespace(perf_counter=Mock(side_effect=[1, 1.02, 2, 2.03])))
    item = task("")
    item.audio = [0.1]
    trace = run(Fake(), item)[0].latency_trace
    assert trace.metrics()["asr_decode_ms"] == pytest.approx(20)
    assert trace.metrics()["asr_inference_ms"] is not None

    item.audio = [0.1]
    item.latency_trace = trace
    retry = run(Fake(), item)[0]
    assert retry.latency_trace.metrics()["asr_decode_ms"] == pytest.approx(30)

    empty = task("")
    empty.audio = []
    assert run(Fake(), empty) == []
    assert empty.latency_trace.metrics()["asr_decode_ms"] == 0


def test_worker_writes_idle_batch_before_close(monkeypatch):
    written = threading.Event()
    write = Mock(side_effect=written.set)
    monkeypatch.setattr(post.CandidateLearningWorker, "WRITE_INTERVAL", 0.05)
    monkeypatch.setattr(post, "_write_candidate_summary", write)
    monkeypatch.setattr(post, "observe_asr_correction_candidate", Mock(return_value=1))
    worker = post.CandidateLearningWorker(None)
    try:
        worker.submit("one")
        worker.submit("two")
        assert written.wait(2)
    finally:
        worker.close()
    write.assert_called_once_with()
    assert worker.suggestions_written == 2


def test_close_does_not_block_on_full_queue(monkeypatch, capsys):
    started, release = threading.Event(), threading.Event()

    def observe(*args, **kwargs):
        started.set()
        release.wait(5)

    monkeypatch.setattr(post, "observe_asr_correction_candidate", observe)
    worker = post.CandidateLearningWorker(None)
    worker.submit("busy")
    assert started.wait(2)
    for _ in range(worker._queue.maxsize):
        worker.submit("queued")
    try:
        with monkeypatch.context() as patch:
            clock = Mock(side_effect=[100, 129.9, 130])
            patch.setattr(post, "time", SimpleNamespace(monotonic=clock))
            for _ in range(3):
                worker.submit("overflow")
            assert worker.dropped == 3
            warnings = capsys.readouterr().err.splitlines()
            assert warnings == [
                "[WARNING] ASR learning queue full dropped=1",
                "[WARNING] ASR learning queue full dropped=3",
            ]
        with monkeypatch.context() as patch:
            join = Mock()
            patch.setattr(worker._thread, "join", join)
            worker.close()
            assert join.call_args.kwargs["timeout"] > 0
            assert "shutdown timed out" in capsys.readouterr().err
    finally:
        release.set()
        worker.close()
    assert not worker._thread.is_alive()


def test_worker_counts_write_failure(monkeypatch, capsys):
    monkeypatch.setattr(post, "_write_candidate_summary", Mock(side_effect=OSError("details")))
    monkeypatch.setattr(post, "observe_asr_correction_candidate", Mock(return_value=1))
    worker = post.CandidateLearningWorker(None)
    worker.submit("one")
    worker.flush()
    worker.close()
    assert worker.write_failures == 1
    assert worker.suggestions_written == 0
    assert "suggestion write failed: OSError count=1" in capsys.readouterr().err


def test_scalar_rule_values():
    corrector = post.ASRTermCorrector([{"canonical": 42, "aliases": [2024, "abc"]}])
    assert corrector.apply("2024 abc") == "42 42"


def test_shutdown_deadline_flushes_pending(monkeypatch):
    write = Mock()
    monkeypatch.setattr(post, "_write_candidate_summary", write)

    def observe(*args, **kwargs):
        worker.submit("backlog")
        worker._stop_at = 0
        worker._closing.set()
        return 1

    monkeypatch.setattr(post, "observe_asr_correction_candidate", observe)
    worker = post.CandidateLearningWorker(None)
    worker.submit("first")
    worker._thread.join(2)
    assert not worker._thread.is_alive()
    assert worker._queue.qsize() == 1
    write.assert_called_once()


def test_old_worker_cannot_write(monkeypatch):
    write = Mock()
    monkeypatch.setattr(post, "_write_candidate_summary", write)
    monkeypatch.setattr(post, "observe_asr_correction_candidate", Mock(return_value=1))
    old = post.CandidateLearningWorker(None)
    old.submit("first")
    old.flush()
    new = post.CandidateLearningWorker(None)
    old.close()
    new.close()
    write.assert_not_called()


def test_sherpa_guard_reasons(monkeypatch):
    from stream_translator_gpt import sherpa_onnx_transcriber as sherpa

    engine = sherpa.SherpaOnnxTranscriber.__new__(sherpa.SherpaOnnxTranscriber)
    sherpa.AudioTranscriber.__init__(engine)
    engine.spec = SimpleNamespace(family="qwen3_asr")
    engine.language = "ja"
    engine.recognizer = Mock()
    engine.recognizer.create_stream.return_value.result = SimpleNamespace(text="foreign lyrics")
    monkeypatch.setattr(sherpa, "is_foreign_for_japanese", lambda text: True)
    for samples, reason in [([], "empty_audio"), ([0.1], "foreign_lyrics")]:
        assert engine.transcribe(samples) == ("", None)
        assert engine._drop_reason == reason
