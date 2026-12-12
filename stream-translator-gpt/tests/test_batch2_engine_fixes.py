import queue
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from stream_translator_gpt.audio_slicer import AudioSlicer
from stream_translator_gpt.audio_transcriber import AudioTranscriber
from stream_translator_gpt.common import AUDIO_STREAM_GAP, SAMPLE_RATE


class FrameVad:
    def get_speech_prob(self, audio):
        return float(abs(audio[0]))

    def process_native_events(self, audio):
        for start in range(0, len(audio), 160):
            frame = audio[start:start + 160]
            speech = bool(frame[0])
            yield frame, SimpleNamespace(is_speech_start=speech, is_speech=speech,
                                         is_speech_end=False)

    def take_pending_audio(self):
        return np.empty(0, dtype=np.float32)

    def reset_states(self):
        pass


def make_slicer(monkeypatch, mode):
    monkeypatch.setattr("stream_translator_gpt.audio_slicer.create_vad_adapter",
                        lambda *args: FrameVad())
    return AudioSlicer(min_audio_length=0.3, max_audio_length=5, target_audio_length=2,
                       continuous_no_speech_threshold=1, dynamic_no_speech_threshold=False,
                       prefix_retention_length=0.25, vad_threshold=0.5,
                       dynamic_vad_threshold=True, slicing_mode=mode)


def run_loop(worker, items):
    inputs = queue.SimpleQueue()
    outputs = queue.SimpleQueue()
    for item in items:
        inputs.put(item)
    inputs.put(None)
    worker.loop(inputs, outputs)
    results = list(iter(outputs.get_nowait, None))
    assert outputs.empty()
    return results


class RecordingTranscriber(AudioTranscriber):
    suppress_consecutive_duplicates = True

    def transcribe(self, audio, initial_prompt=None):
        self.calls.append((initial_prompt, self.resets))
        return "repeated", None

    def reset_context(self):
        self.resets += 1


@pytest.mark.parametrize("mode", ["legacy", "omnivad_native"])
def test_gap_clears_prefix_and_context_before_next_asr(monkeypatch, mode):
    slicer = make_slicer(monkeypatch, mode)
    before = np.full(512, -1.0, dtype=np.float32)
    after = np.full(512, 0.75, dtype=np.float32)
    tasks = run_loop(slicer, [before] * 10 + [AUDIO_STREAM_GAP] + [after] * 10)
    assert [task.reset_context for task in tasks] == [False, True]
    np.testing.assert_array_equal(tasks[1].audio, np.tile(after, 10))
    if mode == "legacy":
        assert list(slicer.vad_prob_buffer) == [0.75] * 10

    asr = RecordingTranscriber()
    asr.calls = []
    asr.resets = 0
    assert run_loop(asr, tasks) == tasks
    assert asr.calls == [(None, 0), (None, 1)]
    assert all(task.audio is None for task in tasks)


@pytest.mark.parametrize("mode", ["legacy", "omnivad_native"])
@pytest.mark.parametrize("speech", [False, True])
def test_eof_short_tail(monkeypatch, mode, speech):
    slicer = make_slicer(monkeypatch, mode)
    audio = np.full(SAMPLE_RATE // 5, float(speech), dtype=np.float32)
    tasks = run_loop(slicer, [audio[i:i + 512] for i in range(0, len(audio), 512)])
    assert len(tasks) == int(speech)
    if speech:
        np.testing.assert_array_equal(tasks[0].audio, audio)
