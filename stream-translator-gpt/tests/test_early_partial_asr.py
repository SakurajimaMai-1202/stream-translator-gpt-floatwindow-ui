"""Deterministic concurrency, lifecycle, and isolation tests for one-shot Early Partial ASR."""
from __future__ import annotations

import queue
import threading
import time
from types import SimpleNamespace

import numpy as np

from stream_translator_gpt.audio_slicer import AudioSlicer, FIRERED_FRAME_LENGTH
from stream_translator_gpt.audio_transcriber import AudioTranscriber
from stream_translator_gpt.common import (
    AUDIO_STREAM_GAP,
    LatestPartialSlot,
    ObservableTaskQueue,
    PartialASRJob,
    SAMPLE_RATE,
    TranslationTask,
)
from stream_translator_gpt.provisional_translator import ProvisionalTranslatorController
from stream_translator_gpt.sherpa_onnx_transcriber import SherpaOnnxTranscriber
from stream_translator_gpt.subtitle_segmenter import SubtitleSegmenter


class _FakeVAD:
    def __init__(self, speech_frames: int):
        self._remaining = speech_frames
        self._started = False

    def process_native_events(self, audio):
        chunks = np.asarray(audio, dtype=np.float32).reshape(-1, FIRERED_FRAME_LENGTH)
        out = []
        for c in chunks:
            if self._remaining > 0:
                start = not self._started
                self._started = True
                self._remaining -= 1
                end = self._remaining == 0
                ev = SimpleNamespace(is_speech_start=start, is_speech=True, is_speech_end=end)
            else:
                ev = SimpleNamespace(is_speech_start=False, is_speech=False, is_speech_end=False)
            out.append((c.copy(), ev))
        return out

    def take_pending_audio(self):
        return np.array([], dtype=np.float32)

    def reset_states(self):
        self._started = False


def test_latest_partial_slot_isolation_and_freshness():
    slot = LatestPartialSlot()
    q = ObservableTaskQueue()
    gen = slot.generation
    job1 = PartialASRJob(segment_id=10, generation=gen, audio=np.zeros(160, dtype=np.float32),
                         speech_samples=32000, submitted_at=1.0)
    job2 = PartialASRJob(segment_id=11, generation=gen, audio=np.zeros(160, dtype=np.float32),
                         speech_samples=32000, submitted_at=2.0)

    assert slot.offer(job1) is True
    assert slot.offer(job2) is True
    # Must never affect ObservableTaskQueue accounting or idle status.
    assert q.qsize() == 0
    assert q.is_idle() is True
    assert q.snapshot()["depth"] == 0

    # Capacity=1: latest replaces older pending job.
    taken = slot.take_latest()
    assert taken is not None and taken.segment_id == 11
    assert slot.take_latest() is None

    # Invalidation blocks stale offers and marks freshness False.
    slot.invalidate(11)
    assert slot.is_fresh(11, gen) is False
    assert slot.offer(job2) is False

    # Clear advances generation and invalidates prior generation jobs.
    new_gen = slot.clear()
    assert new_gen == gen + 1
    assert slot.is_fresh(10, gen) is False


def test_slicer_emits_single_partial_at_2s_and_reuses_reserved_segment_id(monkeypatch):
    # 3.0s speech (300 x 10ms frames) followed by 0.3s silence -> 1 final slice.
    monkeypatch.setattr(
        "stream_translator_gpt.audio_slicer.create_vad_adapter",
        lambda *args, **kwargs: _FakeVAD(speech_frames=300),
    )
    slot = LatestPartialSlot()
    slicer = AudioSlicer(
        min_audio_length=0.7, max_audio_length=6.0, target_audio_length=3.0,
        continuous_no_speech_threshold=0.5, dynamic_no_speech_threshold=False,
        prefix_retention_length=0.25, vad_threshold=0.35, dynamic_vad_threshold=False,
        vad_backend="firered", slicing_mode="omnivad_native",
        partial_slot=slot, early_partial_trigger_s=2.0,
    )

    in_q = queue.SimpleQueue()
    out_q = ObservableTaskQueue()
    captured_partials = []

    orig_offer = slot.offer

    def spy_offer(job):
        captured_partials.append(job)
        return orig_offer(job)

    slot.offer = spy_offer

    # Feed 3.5s audio in 10ms chunks, then EOF.
    for _ in range(350):
        in_q.put(np.full(FIRERED_FRAME_LENGTH, 0.1, dtype=np.float32))
    in_q.put(None)

    slicer.loop(in_q, out_q)

    # Exactly 1 partial emitted at 2.0s speech.
    assert len(captured_partials) == 1
    partial_job = captured_partials[0]
    assert partial_job.speech_samples == 2 * SAMPLE_RATE

    # Final slice reuses the exact same segment_id.
    final_task = out_q.get_nowait()
    assert isinstance(final_task, TranslationTask)
    assert final_task.segment_id == partial_job.segment_id
    # And the partial job was invalidated upon final emission.
    assert slot.is_fresh(partial_job.segment_id, partial_job.generation) is False


def test_sherpa_transcribe_partial_is_stateless_and_preserves_p4t_context():
    class FakeStream:
        def __init__(self):
            self.result = SimpleNamespace(text="  こんにちは配信  ")

        def accept_waveform(self, sr, samples):
            self.sr = sr
            self.samples = samples

    class FakeRecognizer:
        def __init__(self):
            self.calls = 0

        def create_stream(self):
            return FakeStream()

        def decode_stream(self, stream):
            self.calls += 1

    tr = SherpaOnnxTranscriber.__new__(SherpaOnnxTranscriber)
    tr.recognizer = FakeRecognizer()
    tr.spec = SimpleNamespace(family="haas_transducer")
    tr.language = "ja"
    sentinel_audio = np.array([0.25, -0.25], dtype=np.float32)
    tr._previous_audio = sentinel_audio
    tr._previous_end = 12.5
    tr._decode_ms = 42.0
    tr._drop_reason = "sentinel"

    text = tr.transcribe_partial(np.zeros(32000, dtype=np.float32))
    assert text == "こんにちは配信"
    assert tr.recognizer.calls == 1
    # All primary state remains untouched.
    assert tr._previous_audio is sentinel_audio
    assert tr._previous_end == 12.5
    assert tr._decode_ms == 42.0
    assert tr._drop_reason == "sentinel"


def test_transcriber_loop_final_priority_partial_exception_and_late_drop():
    partial_entered = threading.Event()
    release_partial = threading.Event()
    partial_outputs = []
    cancelled_ids = []

    class ControlledTranscriber(AudioTranscriber):
        def __init__(self):
            super().__init__(whisper_filters="none", print_result=False)
            self.partial_calls = 0

        def transcribe(self, audio, initial_prompt=None):
            if len(audio) == 100:
                return "", None  # empty -> must cancel partial
            return "正式字幕です。", None

        def transcribe_partial(self, audio):
            self.partial_calls += 1
            if self.partial_calls == 1:
                raise RuntimeError("transient partial error")
            if self.partial_calls == 2:
                partial_entered.set()
                release_partial.wait(timeout=3.0)
                return "晚到的預覽"
            return "即時預覽字幕"

    slot = LatestPartialSlot()
    tr = ControlledTranscriber()
    tr.partial_slot = slot
    tr.partial_poll_interval = 0.005
    tr.on_partial_transcript = lambda sid, txt: partial_outputs.append((sid, txt))
    tr.on_partial_cancel = lambda sid: cancelled_ids.append(sid)

    in_q = ObservableTaskQueue()
    out_q = queue.SimpleQueue()
    worker = threading.Thread(target=tr.loop, args=(in_q, out_q), daemon=True)
    worker.start()

    try:
        # 1. Partial exception must NOT kill worker.
        slot.offer(PartialASRJob(101, slot.generation, np.zeros(160, dtype=np.float32), 32000, time.perf_counter()))
        time.sleep(0.05)
        assert worker.is_alive()

        # 2. Late partial (invalidated while in flight) must be dropped after decode finishes.
        slot.offer(PartialASRJob(102, slot.generation, np.zeros(160, dtype=np.float32), 32000, time.perf_counter()))
        assert partial_entered.wait(timeout=2.0)
        slot.invalidate(102)
        release_partial.set()
        time.sleep(0.05)
        assert all(sid != 102 for sid, _ in partial_outputs)

        # 3. Fresh partial succeeds.
        slot.offer(PartialASRJob(103, slot.generation, np.zeros(160, dtype=np.float32), 32000, time.perf_counter()))
        deadline = time.monotonic() + 2.0
        while not partial_outputs and time.monotonic() < deadline:
            time.sleep(0.01)
        assert partial_outputs == [(103, "即時預覽字幕")]

        # 4. Empty final transcript cancels its partial segment_id.
        empty_task = TranslationTask(np.zeros(100, dtype=np.float32), (0.0, 1.0), segment_id=103)
        in_q.put(empty_task)
        normal_task = TranslationTask(np.zeros(200, dtype=np.float32), (1.0, 2.0), segment_id=104)
        in_q.put(normal_task)
        in_q.put(None)

        emitted = out_q.get(timeout=2.0)
        assert emitted.segment_id == 104
        assert emitted.transcript == "正式字幕です。"
        assert out_q.get(timeout=2.0) is None
        assert 103 in cancelled_ids
    finally:
        release_partial.set()
        worker.join(timeout=2.0)


def test_segmenter_merge_and_drop_cancel_absorbed_provisional_segments():
    events = []
    controller = ProvisionalTranslatorController(mode="original_preview", emit_fn=events.append)
    segmenter = SubtitleSegmenter(
        assembler_enabled=True,
        assembler_wait_ms=200,
        on_provisional_candidate=controller.submit,
        on_segment_cancelled=controller.cancel,
    )

    # Simulate early partial emitted for segment 201 and 202.
    assert controller.submit(201, "今日はちょっと") is True
    assert controller.submit(202, "話したいことがある") is True

    t1 = TranslationTask(None, (0.0, 2.0), segment_id=201)
    t1.transcript = "今日はちょっと"
    t1.raw_transcript = "今日はちょっと"
    t2 = TranslationTask(None, (2.1, 4.0), segment_id=202)
    t2.transcript = "話したいことがある。"
    t2.raw_transcript = "話したいことがある。"

    in_q = queue.SimpleQueue()
    out_q = queue.SimpleQueue()
    in_q.put(t1)
    in_q.put(t2)
    in_q.put(None)

    segmenter.loop(in_q, out_q)
    merged = out_q.get_nowait()
    assert merged.segment_id == 201
    assert "話したいことがある。" in merged.transcript
    # Absorbed segment 202 must have emitted a cancelled event so no orphan preview remains.
    assert any(ev.segment_id == 202 and ev.state == "cancelled" for ev in events)


def test_slicer_gap_cancels_active_partial_without_orphan(monkeypatch):
    monkeypatch.setattr(
        "stream_translator_gpt.audio_slicer.create_vad_adapter",
        lambda *args, **kwargs: _FakeVAD(speech_frames=500),
    )
    slot = LatestPartialSlot()
    cancelled = []
    slicer = AudioSlicer(
        min_audio_length=5.0, max_audio_length=10.0, target_audio_length=6.0,
        continuous_no_speech_threshold=0.5, dynamic_no_speech_threshold=False,
        prefix_retention_length=0.25, vad_threshold=0.35, dynamic_vad_threshold=False,
        vad_backend="firered", slicing_mode="omnivad_native",
        partial_slot=slot, early_partial_trigger_s=2.0, on_partial_cancel=cancelled.append,
    )
    in_q = queue.SimpleQueue()
    out_q = queue.SimpleQueue()
    # 2.5s speech triggers partial at 2.0s, then transport GAP drops short (<5s) audio.
    for _ in range(250):
        in_q.put(np.full(FIRERED_FRAME_LENGTH, 0.1, dtype=np.float32))
    in_q.put(AUDIO_STREAM_GAP)
    in_q.put(None)

    slicer.loop(in_q, out_q)
    assert len(cancelled) == 1
    assert slot.take_latest() is None


def test_early_partial_cli_and_backend_config_wiring(tmp_path):
    """Verify CLI parser flags and ConfigManager clamping for early_partial_asr settings."""
    import sys
    from pathlib import Path

    app_dir = str(Path(__file__).resolve().parents[2] / "app")
    if app_dir not in sys.path:
        sys.path.insert(0, app_dir)
    from backend.core.config_manager import ConfigManager

    cfg = ConfigManager(config_path=tmp_path / "config.yaml")
    cli_default = cfg.to_main_args()
    assert cli_default["provisional_translation_mode"] == "original_preview"
    assert cli_default["early_partial_asr_enabled"] is True
    assert cli_default["early_partial_trigger_s"] == 2.0
    assert cli_default["startup_audio_buffer_mode"] == "low_latency"

    cfg.update_config({"translation": {
        "provisional_translation_mode": "original_preview",
        "early_partial_asr_enabled": True,
        "early_partial_trigger_s": 0.2,  # clamped to 0.8
    }})
    cli_low = cfg.to_main_args()
    assert cli_low["early_partial_asr_enabled"] is True
    assert cli_low["early_partial_trigger_s"] == 0.8

    cfg.update_config({"translation": {"early_partial_trigger_s": 99.0}})
    assert cfg.to_main_args()["early_partial_trigger_s"] == 6.0

    cfg.update_config({"translation": {"early_partial_trigger_s": float("nan")}})
    assert cfg.to_main_args()["early_partial_trigger_s"] == 2.0


def test_early_partial_never_requests_translation_in_provisional_translate_mode():
    """P0-1 guard: Early Partial must emit original-only preview and never call translate_fn."""
    events = []
    translate_calls = []
    controller = ProvisionalTranslatorController(
        mode="provisional_translate",
        translate_fn=lambda text: translate_calls.append(text) or "譯文",
        emit_fn=events.append,
        emit_original_immediately=True,
    )
    assert controller.submit_original_only(301, "今日は長文配信です") is True
    controller.flush_sync()
    assert translate_calls == []
    assert len(events) == 1
    assert events[0].segment_id == 301
    assert events[0].original == "今日は長文配信です"
    assert events[0].translated == ""


def test_gap_cancel_between_freshness_check_and_publish_leaves_no_orphan():
    """P0-2 guard: if cancel(segment_id) runs before submit_original_only(), late publish is dropped."""
    events = []
    controller = ProvisionalTranslatorController(mode="original_preview", emit_fn=events.append)
    # Cancel arrives before partial finishes publishing (segment not yet in _active).
    assert controller.cancel(401) is None
    # Late partial publish arrives right after cancel -> must be dropped as stale.
    assert controller.submit_original_only(401, "晚到的預覽字幕") is False
    assert events == []
    assert controller.stats().dropped_stale == 1


def test_preloaded_transcriber_clears_partial_hooks_when_disabled_next_run(monkeypatch):
    """P0-3 guard: reusing a preloaded transcriber with mode=off leaves zero partial state."""
    from stream_translator_gpt.pipeline_runner import run_inprocess_pipeline

    class DummyGetter:
        def loop(self, output_queue):
            output_queue.put(None)

    class DummySlicer:
        slicing_mode = "omnivad_native"
        def enable_early_partial(self, slot, trigger_s):
            self._partial_slot = slot

        def loop(self, input_queue, output_queue):
            assert input_queue.get() is None
            output_queue.put(None)

    class DummyTranscriber(AudioTranscriber):
        def __init__(self):
            super().__init__(whisper_filters="none", print_result=False)

        def transcribe(self, audio, initial_prompt=None):
            return "", None

        def transcribe_partial(self, audio):
            return "預覽"

    monkeypatch.setattr("stream_translator_gpt.pipeline_runner.create_audio_getter", lambda *a, **k: DummyGetter())
    monkeypatch.setattr("stream_translator_gpt.pipeline_runner.create_slicer", lambda *a, **k: DummySlicer())

    tr = DummyTranscriber()
    # Run 1: enabled
    run_inprocess_pipeline("dummy.wav", {
        "emit_json_events": True,
        "provisional_translation_mode": "original_preview",
        "early_partial_asr_enabled": True,
        "early_partial_trigger_s": 2.0,
    }, tr)
    assert tr.partial_slot is None
    assert tr.on_partial_transcript is None
    assert tr.on_partial_cancel is None

    # Run 2: off (must stay clean during and after run)
    run_inprocess_pipeline("dummy.wav", {
        "emit_json_events": True,
        "provisional_translation_mode": "off",
        "early_partial_asr_enabled": False,
    }, tr)
    assert tr.partial_slot is None
    assert tr.on_partial_transcript is None
    assert tr.on_partial_cancel is None


def test_config_manager_rejects_string_false_for_early_partial(tmp_path):
    """P1 guard: string 'false' in config must not evaluate to True."""
    import sys
    from pathlib import Path

    app_dir = str(Path(__file__).resolve().parents[2] / "app")
    if app_dir not in sys.path:
        sys.path.insert(0, app_dir)
    from backend.core.config_manager import ConfigManager

    cfg = ConfigManager(config_path=tmp_path / "config.yaml")
    cfg.update_config({"translation": {"early_partial_asr_enabled": "false"}})
    assert cfg.to_main_args()["early_partial_asr_enabled"] is False


def test_slicer_emits_periodic_partials_on_long_utterance_and_skips_near_hard_cut(monkeypatch):
    # 10.0s continuous speech with max_audio_length=12.0, trigger=2.0, interval=2.5
    # Expected partials at 2.0s, 4.5s, 7.0s, 9.5s (4 updates), all sharing final segment_id.
    monkeypatch.setattr(
        "stream_translator_gpt.audio_slicer.create_vad_adapter",
        lambda *args, **kwargs: _FakeVAD(speech_frames=1000),
    )
    slot = LatestPartialSlot()
    slicer = AudioSlicer(
        min_audio_length=0.7, max_audio_length=12.0, target_audio_length=3.0,
        continuous_no_speech_threshold=0.5, dynamic_no_speech_threshold=False,
        prefix_retention_length=0.25, vad_threshold=0.35, dynamic_vad_threshold=False,
        vad_backend="firered", slicing_mode="omnivad_native",
        partial_slot=slot, early_partial_trigger_s=2.0, early_partial_interval_s=2.5,
    )

    in_q = queue.SimpleQueue()
    out_q = ObservableTaskQueue()
    captured_partials = []
    orig_offer = slot.offer

    def spy_offer(job):
        captured_partials.append(job)
        return orig_offer(job)

    slot.offer = spy_offer

    for _ in range(1050):
        in_q.put(np.full(FIRERED_FRAME_LENGTH, 0.1, dtype=np.float32))
    in_q.put(None)

    slicer.loop(in_q, out_q)

    assert [round(j.speech_samples / SAMPLE_RATE, 2) for j in captured_partials] == [2.0, 4.5, 7.0, 9.5]
    final_task = out_q.get_nowait()
    assert isinstance(final_task, TranslationTask)
    assert all(j.segment_id == final_task.segment_id for j in captured_partials)
    assert slot.is_fresh(final_task.segment_id, captured_partials[-1].generation) is False


def test_submit_original_only_deduplicates_identical_text_and_increments_revision():
    events = []
    controller = ProvisionalTranslatorController(mode="original_preview", emit_fn=events.append)

    assert controller.submit_original_only(501, "始まりました") is True
    assert controller.submit_original_only(501, "始まりました") is False  # unchanged -> skipped
    assert controller.submit_original_only(501, "始まりました!だって僕は") is True

    assert len(events) == 2
    assert events[0].segment_id == 501 and events[0].revision == 1
    assert events[1].segment_id == 501 and events[1].revision == 2
    assert events[1].original == "始まりました!だって僕は"


def test_latest_partial_slot_auto_throttle_transitions_and_jitter_tolerance():
    slot = LatestPartialSlot(slow_ms=250.0, pause_ms=500.0, hard_pause_ms=1000.0, consecutive_limit=2)
    assert slot.mode == LatestPartialSlot.MODE_PERIODIC

    # Single spike >= 250ms followed by fast decode does NOT downgrade (jitter tolerance).
    assert slot.record_decode_ms(300.0) is None
    assert slot.mode == LatestPartialSlot.MODE_PERIODIC
    assert slot.record_decode_ms(80.0) is None
    assert slot.mode == LatestPartialSlot.MODE_PERIODIC

    # Two consecutive >= 250ms downgrades periodic -> oneshot.
    assert slot.record_decode_ms(260.0) is None
    assert slot.record_decode_ms(310.0) == LatestPartialSlot.MODE_ONESHOT
    assert slot.mode == LatestPartialSlot.MODE_ONESHOT

    # Two consecutive >= 500ms downgrades oneshot -> paused and rejects future offers.
    assert slot.record_decode_ms(520.0) is None
    assert slot.record_decode_ms(610.0) == LatestPartialSlot.MODE_PAUSED
    assert slot.mode == LatestPartialSlot.MODE_PAUSED
    job = PartialASRJob(901, slot.generation, np.zeros(160, dtype=np.float32), 32000, time.perf_counter())
    assert slot.offer(job) is False

    # Single >= 1000ms immediately pauses.
    slot2 = LatestPartialSlot(slow_ms=250.0, pause_ms=500.0, hard_pause_ms=1000.0, consecutive_limit=2)
    assert slot2.record_decode_ms(1050.0) == LatestPartialSlot.MODE_PAUSED
    assert slot2.mode == LatestPartialSlot.MODE_PAUSED


def test_slicer_respects_oneshot_and_paused_throttle_modes(monkeypatch):
    # In oneshot mode, 10s speech must emit only 1 partial (at 2.0s), not periodic refreshes.
    monkeypatch.setattr(
        "stream_translator_gpt.audio_slicer.create_vad_adapter",
        lambda *args, **kwargs: _FakeVAD(speech_frames=1000),
    )
    slot = LatestPartialSlot()
    slot.record_decode_ms(300.0)
    slot.record_decode_ms(300.0)
    assert slot.mode == LatestPartialSlot.MODE_ONESHOT

    slicer = AudioSlicer(
        min_audio_length=0.7, max_audio_length=12.0, target_audio_length=3.0,
        continuous_no_speech_threshold=0.5, dynamic_no_speech_threshold=False,
        prefix_retention_length=0.25, vad_threshold=0.35, dynamic_vad_threshold=False,
        vad_backend="firered", slicing_mode="omnivad_native",
        partial_slot=slot, early_partial_trigger_s=2.0, early_partial_interval_s=2.5,
    )
    captured = []
    orig_offer = slot.offer
    slot.offer = lambda job: (captured.append(job), orig_offer(job))[1]

    in_q = queue.SimpleQueue()
    out_q = ObservableTaskQueue()
    for _ in range(1050):
        in_q.put(np.full(FIRERED_FRAME_LENGTH, 0.1, dtype=np.float32))
    in_q.put(None)
    slicer.loop(in_q, out_q)
    assert [round(j.speech_samples / SAMPLE_RATE, 2) for j in captured] == [2.0]

    # In paused mode, 0 partials are emitted.
    monkeypatch.setattr(
        "stream_translator_gpt.audio_slicer.create_vad_adapter",
        lambda *args, **kwargs: _FakeVAD(speech_frames=1000),
    )
    slot.record_decode_ms(1200.0)
    assert slot.mode == LatestPartialSlot.MODE_PAUSED
    captured.clear()
    slicer2 = AudioSlicer(
        min_audio_length=0.7, max_audio_length=12.0, target_audio_length=3.0,
        continuous_no_speech_threshold=0.5, dynamic_no_speech_threshold=False,
        prefix_retention_length=0.25, vad_threshold=0.35, dynamic_vad_threshold=False,
        vad_backend="firered", slicing_mode="omnivad_native",
        partial_slot=slot, early_partial_trigger_s=2.0, early_partial_interval_s=2.5,
    )
    in_q2 = queue.SimpleQueue()
    out_q2 = ObservableTaskQueue()
    for _ in range(1050):
        in_q2.put(np.full(FIRERED_FRAME_LENGTH, 0.1, dtype=np.float32))
    in_q2.put(None)
    slicer2.loop(in_q2, out_q2)
    assert captured == []


def test_enable_early_partial_after_construction_covers_first_utterance(monkeypatch):
    # The pipeline attaches the slot after building the slicer; the first utterance must preview too.
    monkeypatch.setattr(
        "stream_translator_gpt.audio_slicer.create_vad_adapter",
        lambda *args, **kwargs: _FakeVAD(speech_frames=300),
    )
    slicer = AudioSlicer(
        min_audio_length=0.7, max_audio_length=12.0, target_audio_length=3.0,
        continuous_no_speech_threshold=0.5, dynamic_no_speech_threshold=False,
        prefix_retention_length=0.25, vad_threshold=0.35, dynamic_vad_threshold=False,
        vad_backend="firered", slicing_mode="omnivad_native",
    )
    slot = LatestPartialSlot()
    slicer.enable_early_partial(slot, 2.0)
    captured = []
    slot.offer = lambda job: captured.append(job) or True

    in_q = queue.SimpleQueue()
    for _ in range(350):
        in_q.put(np.full(FIRERED_FRAME_LENGTH, 0.1, dtype=np.float32))
    in_q.put(None)
    slicer.loop(in_q, ObservableTaskQueue())
    assert [round(job.speech_samples / SAMPLE_RATE, 2) for job in captured] == [2.0]
