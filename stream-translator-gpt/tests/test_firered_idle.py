"""Native FireRed inference may sleep, but its sample clock must keep running."""
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from stream_translator_gpt.audio_slicer import FireRedVADAdapter, FIRERED_FRAME_LENGTH
from stream_translator_gpt.common import SAMPLE_RATE


@pytest.fixture
def adapter(monkeypatch):
    class Model:
        calls = 0
        event = None

        def process(self, chunk):
            self.calls += 1
            return self.event

        def reset(self):
            self.calls = 0

    monkeypatch.setitem(sys.modules, 'omnivad', SimpleNamespace(OmniStreamVAD=lambda **kw: Model()))
    return FireRedVADAdapter(0.35)


def test_idle_preserves_remainder_and_first_quiet_sample(adapter):
    size = FIRERED_FRAME_LENGTH
    zeros = np.zeros(2 * SAMPLE_RATE + 17, np.float32)
    frames = adapter.process_native_events(zeros)
    assert len(frames) * size == 2 * SAMPLE_RATE
    assert adapter.model.calls == SAMPLE_RATE // size
    tiny = np.zeros(size, np.float32)
    tiny[0] = -1e-10
    frames = adapter.process_native_events(tiny)
    tiny[:] = 0
    assert adapter.model.calls == SAMPLE_RATE // size + 1
    assert frames[0][0][17] == np.float32(-1e-10)
    assert len(adapter.take_pending_audio()) == 17


def test_active_speech_waits_for_end_and_reset_wakes(adapter):
    frame = np.zeros(FIRERED_FRAME_LENGTH, np.float32)
    adapter.model.event = SimpleNamespace(is_speech=True, is_speech_start=True, is_speech_end=False)
    adapter.process_native_events(frame)
    adapter.model.event = None
    adapter.process_native_events(np.zeros(2 * SAMPLE_RATE, np.float32))
    assert adapter.model.calls == 1 + 2 * SAMPLE_RATE // len(frame)
    adapter.model.event = SimpleNamespace(is_speech=False, is_speech_start=False, is_speech_end=True)
    adapter.process_native_events(frame)
    adapter.model.event = None
    adapter.process_native_events(np.zeros(2 * SAMPLE_RATE, np.float32))
    assert adapter.model.calls == 2 + 3 * SAMPLE_RATE // len(frame)
    adapter.reset_states()
    adapter.process_native_events(frame)
    assert adapter.model.calls == 1



def test_native_sleep_keeps_onset_clock_and_prefix(adapter, monkeypatch):
    from stream_translator_gpt import audio_slicer

    monkeypatch.setattr(audio_slicer, 'create_vad_adapter', lambda *args: adapter)
    slicer = audio_slicer.AudioSlicer(
        0.1, 8, 3, 0.5, False, 0.25, 0.35, False, slicing_mode='omnivad_native',
    )
    zeros = np.zeros(512, np.float32)
    for _ in range(125):
        slicer.put(zeros)
    assert slicer._buffer_duration() == 0.25
    assert slicer.last_slice_second == 3.75
    adapter.model.event = SimpleNamespace(is_speech=True, is_speech_start=True, is_speech_end=False)
    onset = np.full(FIRERED_FRAME_LENGTH, 1e-8, np.float32)
    slicer.put(onset)
    assert slicer._buffer_duration() == 0.26
    audio, bounds = slicer.slice()
    assert bounds == pytest.approx((3.75, 4.01))
    np.testing.assert_array_equal(audio[-len(onset):], onset)
    assert slicer._buffer_duration() == 0.0
