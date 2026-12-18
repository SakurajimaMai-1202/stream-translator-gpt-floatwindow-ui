import queue
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from stream_translator_gpt.asr_postprocessor import CandidateLearningWorker
from stream_translator_gpt.asr_preload import build_asr_config
from stream_translator_gpt.audio_slicer import AudioSlicer
from stream_translator_gpt.audio_transcriber import AudioTranscriber, Qwen3ASRTranscriber, _filter_text
from stream_translator_gpt.common import TranslationTask


def run_loop(worker, items):
    inputs, outputs = queue.SimpleQueue(), queue.SimpleQueue()
    for item in items:
        inputs.put(item)
    inputs.put(None)
    worker.loop(inputs, outputs)
    return list(iter(outputs.get_nowait, None))


@pytest.mark.parametrize("mode", ["legacy", "omnivad_native"])
def test_padded_speech_reaches_qwen(monkeypatch, mode):
    def native_events(frame):
        speech = bool(frame.any())
        yield frame, SimpleNamespace(is_speech=speech, is_speech_start=speech, is_speech_end=False)

    vad = SimpleNamespace(get_speech_prob=lambda frame: float(frame.any()),
                          process_native_events=native_events, take_pending_audio=lambda: [])
    monkeypatch.setattr("stream_translator_gpt.audio_slicer.create_vad_adapter", lambda *args: vad)
    slicer = AudioSlicer(0.01, 10, 1, 2, False, 0.3, 0.5, False, slicing_mode=mode)
    silence = np.zeros(512, dtype=np.float32)
    speech = np.full_like(silence, 0.01)
    task, = run_loop(slicer, [silence] * 5 + [speech] + [silence] * 5)
    assert np.sqrt(np.mean(task.audio ** 2)) < 0.005
    assert task.speech_rms == pytest.approx(0.01)

    transcriber = Qwen3ASRTranscriber.__new__(Qwen3ASRTranscriber)
    AudioTranscriber.__init__(transcriber)
    transcriber.language = "English"
    transcriber.rms_threshold = 0.005
    transcriber.model = Mock()
    transcriber.model.transcribe.return_value = [{"text": "hello"}]
    quiet = TranslationTask(silence, (1, 2), speech_rms=0.0)
    assert run_loop(transcriber, [task, quiet]) == [task]
    assert task.transcript == "hello"
    transcriber.model.transcribe.assert_called_once()


def test_duplicate_window_uses_last_emitted_end():
    class Repeat(AudioTranscriber):
        suppress_consecutive_duplicates = True

        def transcribe(self, audio, initial_prompt=None):
            return "repeat me", None

    tasks = [TranslationTask(None, times) for times in [(0, 1), (5, 6), (7, 8), (8, 9), (14, 15)]]
    tasks[3].reset_context = True
    assert run_loop(Repeat(), tasks) == [tasks[0], tasks[3], tasks[4]]


@pytest.mark.parametrize("setting", ["", "none", " NoNe "])
def test_explicit_filter_disable(setting):
    text = "again again again \U0001f600"
    config = build_asr_config({"transcription_filters": setting})
    assert config.transcription_filters == setting
    assert _filter_text(text, config.transcription_filters) == text
    assert _filter_text(text, None) == text


def test_learning_worker_flushes_on_background_thread(monkeypatch):
    calls = []

    def observe(corrector, text, segment_id, *, defer_write, generation):
        calls.append((threading.get_ident(), text, segment_id))

    monkeypatch.setattr("stream_translator_gpt.asr_postprocessor.observe_asr_correction_candidate", observe)
    worker = CandidateLearningWorker(None)
    try:
        worker.submit("first", segment_id=1)
        worker.flush()
        assert len(calls) == 1
        worker.submit("second", segment_id=2)
    finally:
        worker.close()
    assert [(text, segment) for _, text, segment in calls] == [("first", 1), ("second", 2)]
    assert all(thread != threading.get_ident() for thread, _, _ in calls)
