from types import SimpleNamespace

import numpy as np
import pytest

from stream_translator_gpt import audio_slicer


FRAME = audio_slicer.FIRERED_FRAME_LENGTH
PREFIX = audio_slicer.SAMPLE_RATE // 4


@pytest.fixture
def slicer(monkeypatch):
    vad = SimpleNamespace(process_native_events=lambda audio: [(audio, vad.event)])
    monkeypatch.setattr(audio_slicer, 'create_vad_adapter', lambda *args: vad)
    return audio_slicer.AudioSlicer(
        min_audio_length=0.1, max_audio_length=1.0, target_audio_length=0.5,
        continuous_no_speech_threshold=0.2, dynamic_no_speech_threshold=False,
        prefix_retention_length=0.25, vad_threshold=0.5, dynamic_vad_threshold=False,
        slicing_mode='omnivad_native',
    )


def feed(slicer, marker, frames, *, speech=False):
    segments = []
    for i in range(frames):
        slicer.vad.event = SimpleNamespace(
            is_speech_start=speech and i == 0,
            is_speech=speech,
            is_speech_end=speech and i == frames - 1,
        )
        slicer.put(np.full(FRAME, marker(i) if callable(marker) else marker, dtype=np.float32))
        if slicer.should_slice():
            segments.append(slicer.slice())
    return segments


def test_silence_drops_previous_speech_and_preserves_new_onset(slicer):
    assert len(feed(slicer, 0.75, 50, speech=True)) == 1
    assert not feed(slicer, 0, 300)
    # Five frames of onset before the detector reports START.
    assert not feed(slicer, 0.25, 5)
    (audio, time_range), = feed(slicer, 0.5, 50, speech=True)
    assert not np.any(audio == 0.75)
    np.testing.assert_array_equal(audio[:PREFIX - 5 * FRAME], 0)
    np.testing.assert_array_equal(audio[PREFIX - 5 * FRAME:PREFIX], 0.25)
    np.testing.assert_array_equal(audio[PREFIX:], 0.5)
    assert time_range == pytest.approx((3.30, 4.05))


def test_continuous_speech_keeps_overlap_only_until_end(slicer):
    (first, first_range), (second, second_range) = feed(slicer, lambda i: i / 256, 150, speech=True)
    assert first_range == pytest.approx((0, 1.01))
    assert second_range == pytest.approx((1.01, 1.50))
    assert len(second) == PREFIX + 49 * FRAME
    np.testing.assert_array_equal(second[:PREFIX], first[-PREFIX:])
    assert slicer.prefix_audio_buffer == []
