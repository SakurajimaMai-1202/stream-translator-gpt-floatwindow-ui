import queue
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


def long_slicer(monkeypatch, enabled=True, mode='omnivad_native'):
    vad = SimpleNamespace(process_native_events=lambda audio: [(audio, vad.event)],
                          get_speech_prob=lambda audio: 1.0)
    monkeypatch.setattr(audio_slicer, 'create_vad_adapter', lambda *args: vad)
    return audio_slicer.AudioSlicer(
        0.7, 10, 3, 0.5, False, 0.25, 0.35, False, slicing_mode=mode,
        omnivad_adaptive_cut_enabled=enabled,
    )


def test_adaptive_pause_preserves_samples_timeline_and_energy(monkeypatch):
    slicer = long_slicer(monkeypatch)
    sr = audio_slicer.SAMPLE_RATE
    signal = np.sin(2 * np.pi * 440 * np.arange(12 * sr) / sr).astype(np.float32)
    signal[11 * sr:11 * sr + 12 * FRAME] *= 0.15
    segments = []
    for i, frame in enumerate(signal.reshape(-1, FRAME)):
        slicer.vad.event = SimpleNamespace(is_speech_start=i == 0, is_speech=True, is_speech_end=i == 1199)
        slicer.put(frame)
        if slicer.should_slice():
            audio, interval = slicer.slice()
            assert slicer.last_speech_rms == pytest.approx(np.sqrt(np.mean(audio.astype(float) ** 2)))
            assert slicer.last_latency_trace.audio_duration_ms == pytest.approx(len(audio) / sr * 1000)
            if not segments:
                assert slicer.last_slice_boundary == 'adaptive_pause'
                assert slicer.last_slice_second == pytest.approx(11.052)
                assert slicer.prefix_audio_buffer == []
                assert len(slicer.audio_buffer[0]) == int(0.048 * sr)
                retained = signal[len(audio):(i + 1) * FRAME]
                assert slicer._speech_sample_count == len(retained)
                assert slicer._speech_sq_sum == pytest.approx(np.sum(retained.astype(float) ** 2))
                assert slicer._native_active and slicer.speech_count
            else:
                trace = slicer.last_latency_trace
                assert trace.capture_started_at <= trace.first_speech_at <= trace.last_speech_at <= trace.slice_emitted_at
            segments.append((audio, interval))
    (head, first), (tail, second) = segments
    np.testing.assert_array_equal(np.concatenate([head, tail]), signal)
    assert first == pytest.approx((0, len(head) / sr))
    assert second == pytest.approx((first[1], 12))


def test_native_first_slice_after_idle(monkeypatch):
    slicer = long_slicer(monkeypatch)
    silence = np.zeros(FRAME, dtype=np.float32)
    slicer.vad.event = None
    for _ in range(100):
        slicer.put(silence)
        assert not slicer.should_slice()
    assert not slicer.speech_count
    assert sum(map(len, slicer.audio_buffer)) == PREFIX

    # A short utterance ends after 8 speech and 20 silent frames. The
    # remaining silence fills the buffer to 700 ms including pre-roll.
    for i in range(1, 51):
        slicer.vad.event = SimpleNamespace(
            is_speech_start=i == 1, is_speech=i <= 8, is_speech_end=i == 28,
        )
        slicer.put(np.ones_like(silence) if i <= 8 else silence)
        if slicer.should_slice():
            audio, _ = slicer.slice()
            assert i * FRAME * 1000 / audio_slicer.SAMPLE_RATE == 450
            assert len(audio) == PREFIX + i * FRAME
            break
    else:
        pytest.fail("No slice after 500 ms of new audio")


@pytest.mark.parametrize('gap,extra,new_frame', [
    (False, 0, False), (True, 0, False), (True, 1, False),
    (False, 1, False), (False, FRAME - 1, False), (False, 1, True),
])
def test_adaptive_tail_at_stream_boundary(monkeypatch, gap, extra, new_frame):
    slicer = long_slicer(monkeypatch)
    incoming, outgoing = queue.SimpleQueue(), queue.SimpleQueue()
    slicer.vad.process_native_events = lambda audio: [
        (audio, SimpleNamespace(is_speech_start=not slicer._native_active, is_speech=True, is_speech_end=False))
    ]
    slicer.vad.take_pending_audio = lambda: np.ones(extra, dtype=np.float32)
    def reset_states():
        assert not slicer.audio_buffer  # GAP discarded the tail before EOF.

    slicer.vad.reset_states = reset_states
    for i in range(1110 + int(new_frame)):
        incoming.put(np.full(FRAME, 0.5 if i < 1100 else 0.001, dtype=np.float32))
    if gap:
        # Short tails are deliberately discarded across transport gaps.
        incoming.put(audio_slicer.AUDIO_STREAM_GAP)
    incoming.put(None)
    slicer.loop(incoming, outgoing)
    assert outgoing.get_nowait().audio_boundary == 'adaptive_pause'
    if new_frame:
        continuation = outgoing.get_nowait()
        assert len(continuation.audio) == int(0.048 * audio_slicer.SAMPLE_RATE) + FRAME + extra
        trace = continuation.latency_trace
        assert trace.capture_started_at <= trace.first_speech_at <= trace.last_speech_at <= trace.slice_emitted_at
    assert outgoing.get_nowait() is None
    assert not slicer.audio_buffer


@pytest.mark.parametrize('enabled,frames', [(True, 1400), (False, 1001)])
def test_native_hard_limit_preserves_prefix(monkeypatch, enabled, frames):
    slicer = long_slicer(monkeypatch, enabled)
    for i in range(frames):
        slicer.vad.event = SimpleNamespace(is_speech_start=i == 0, is_speech=True, is_speech_end=False)
        slicer.put(np.full(FRAME, 0.5, dtype=np.float32))
        assert slicer.should_slice() == (i == frames - 1)
    _, interval = slicer.slice()
    assert interval == pytest.approx((0, frames / 100))
    assert slicer.last_slice_boundary == 'max_length'
    assert len(np.concatenate(slicer.prefix_audio_buffer)) == PREFIX


def test_legacy_ignores_adaptive_cut(monkeypatch):
    slicer = long_slicer(monkeypatch, mode='legacy')
    for _ in range(int(10 / audio_slicer.FRAME_DURATION)):
        slicer.put(np.ones(512, dtype=np.float32))
        assert not slicer.should_slice()
    slicer.put(np.ones(512, dtype=np.float32))
    assert slicer.should_slice()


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

@pytest.mark.parametrize("gap", [False, True])
def test_task_overlap_tracks_hard_cut_prefix_and_reconnect(slicer, gap):
    incoming, outgoing = queue.SimpleQueue(), queue.SimpleQueue()
    slicer.vad.process_native_events = lambda packet: [packet]
    slicer.vad.take_pending_audio = lambda: np.empty(0, dtype=np.float32)
    slicer.vad.reset_states = lambda: None

    def utterance(frames, marker, *, start, end):
        for i in range(frames):
            incoming.put((np.full(FRAME, marker, dtype=np.float32), SimpleNamespace(
                is_speech_start=start and i == 0,
                is_speech=True,
                is_speech_end=end and i == frames - 1,
            )))

    utterance(101, 1, start=True, end=False)
    if gap:
        incoming.put(audio_slicer.AUDIO_STREAM_GAP)
    utterance(50, 2, start=gap, end=True)
    utterance(50, 3, start=True, end=True)
    incoming.put(None)
    slicer.loop(incoming, outgoing)

    hard_cut = outgoing.get_nowait()
    assert hard_cut.audio_boundary == "max_length"
    assert hard_cut.audio_overlap_ms == 0
    second = outgoing.get_nowait()
    assert second.audio_boundary == "speech_end"
    assert second.reset_context is gap
    assert second.audio_overlap_ms == (0 if gap else 250)
    assert len(second.audio) == 50 * FRAME + (0 if gap else PREFIX)
    if not gap:
        np.testing.assert_array_equal(second.audio[:PREFIX], hard_cut.audio[-PREFIX:])
    normal = outgoing.get_nowait()
    assert normal.audio_overlap_ms == 0
    assert outgoing.get_nowait() is None


def test_native_silence_vad_reset_is_conservative_and_preserves_preroll(monkeypatch):
    slicer = long_slicer(monkeypatch)
    resets = []
    slicer.vad.reset_states = lambda: resets.append("reset")
    silence = np.zeros(FRAME, dtype=np.float32)

    # Less than 4.0s (400 frames of 10ms) of silence must not reset VAD.
    slicer.vad.event = None
    for _ in range(399):
        slicer.put(silence)
    assert resets == []
    assert sum(map(len, slicer.audio_buffer)) == PREFIX

    # Reaching 4.0s triggers exactly one conservative reset and preserves pre-roll.
    slicer.put(silence)
    assert len(resets) == 1
    assert slicer._native_vad_silence_resets == 1
    assert sum(map(len, slicer.audio_buffer)) == PREFIX

    # Continuing silence to 10.0s does not repeatedly reset VAD.
    for _ in range(600):
        slicer.put(silence)
    assert len(resets) == 1
    assert sum(map(len, slicer.audio_buffer)) == PREFIX

    # After new speech ends, another 4.0s silence can trigger one fresh reset.
    slicer.vad.event = SimpleNamespace(is_speech_start=True, is_speech=True, is_speech_end=True)
    slicer.put(np.ones(FRAME, dtype=np.float32))
    slicer.slice()
    slicer.vad.event = None
    for _ in range(400):
        slicer.put(silence)
    assert len(resets) == 2

