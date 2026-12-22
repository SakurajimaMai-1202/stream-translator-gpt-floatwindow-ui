import json
import math
import numpy as np
import pytest

from stream_translator_gpt.common import LatencyTrace, TranslationTask
from stream_translator_gpt.latency_stats import (
    InferenceWasteStats,
    LatencyBreakdown,
    LatencyWindow,
    PIPELINE_STAGE_METRICS,
    PipelineTelemetry,
    load_request_log_telemetry,
)


def _make_full_trace(
    *,
    trace_id: str = "t1",
    speech_to_slice: float = 0.2,
    asr_queue: float = 0.05,
    asr_inference: float = 0.3,
    assembler_wait: float = 0.1,
    translation_queue: float = 0.08,
    translation_inference: float = 0.4,
    retirement_wait: float = 0.15,
    exporter_queue: float = 0.02,
) -> LatencyTrace:
    t0 = 10.0
    t_slice = t0 + speech_to_slice
    t_asr_start = t_slice + asr_queue
    t_asr_end = t_asr_start + asr_inference
    t_asm_end = t_asr_end + assembler_wait
    t_tr_start = t_asm_end + translation_queue
    t_tr_end = t_tr_start + translation_inference
    t_retired = t_tr_end + retirement_wait
    t_delivered = t_retired + exporter_queue
    trace = LatencyTrace(
        trace_id=trace_id,
        audio_duration_ms=2000.0,
        capture_started_at=t0 - 0.5,
        first_speech_at=t0 - 0.3,
        last_speech_at=t0,
        slice_emitted_at=t_slice,
        asr_queued_at=t_slice,
        asr_started_at=t_asr_start,
        asr_finished_at=t_asr_end,
        assembler_received_at=t_asr_end,
        assembler_emitted_at=t_asm_end,
        translation_queued_at=t_asm_end,
        translation_started_at=t_tr_start,
        translation_finished_at=t_tr_end,
        subtitle_delivered_at=t_delivered,
    )
    trace.translation_retired_at = t_retired
    return trace


def test_latency_window_tracks_retirement_wait_and_ignores_invalid_values():
    window = LatencyWindow(maxlen=4)
    window.add({"retirement_wait_ms": 12.5, "end_to_end_ms": 100.0})
    window.add({"retirement_wait_ms": True, "end_to_end_ms": float("nan")})
    window.add({"retirement_wait_ms": 27.5, "end_to_end_ms": float("inf")})

    snapshot = window.snapshot()
    assert snapshot["sample_count"] == 3
    assert snapshot["metrics"]["retirement_wait_ms"]["latest"] == 27.5
    assert snapshot["metrics"]["retirement_wait_ms"]["p50"] == 20.0
    assert snapshot["metrics"]["end_to_end_ms"]["latest"] == 100.0


def test_latency_breakdown_computes_all_pipeline_stages_and_percentiles():
    breakdown = LatencyBreakdown()
    for i in range(1, 101):
        breakdown.add({
            "speech_to_slice_ms": float(i),
            "asr_queue_ms": float(i * 0.5),
            "asr_inference_ms": float(i * 2),
            "assembler_wait_ms": float(i * 0.25),
            "translation_queue_ms": float(i * 0.4),
            "translation_inference_ms": float(i * 3),
            "retirement_wait_ms": float(i * 0.6),
            "exporter_queue_ms": float(i * 0.1),
            "end_to_end_ms": float(i * 10),
            "first_speech_to_delivery_ms": float(i * 12),
        })

    data = breakdown.to_dict()
    assert data["sample_count"] == 100
    assert tuple(data["stages"].keys()) == PIPELINE_STAGE_METRICS

    e2e = data["stages"]["end_to_end_ms"]
    assert e2e["count"] == 100
    assert e2e["mean"] == pytest.approx(505.0)
    assert e2e["p50"] == pytest.approx(505.0)
    assert e2e["p95"] == pytest.approx(950.5)
    assert e2e["p99"] == pytest.approx(990.1)
    assert e2e["max"] == pytest.approx(1000.0)

    retire = data["stages"]["retirement_wait_ms"]
    assert retire["count"] == 100
    assert retire["max"] == pytest.approx(60.0)

    report = breakdown.format_report()
    assert "Latency Breakdown (ms) [samples=100]" in report
    assert "retirement_wait_ms" in report
    assert "end_to_end_ms" in report


def test_latency_breakdown_empty_report_and_maxlen():
    empty = LatencyBreakdown()
    assert empty.to_dict() == {"sample_count": 0, "stages": {}}
    assert "(no latency samples)" in empty.format_report()

    bounded = LatencyBreakdown(maxlen=2)
    for val in (10.0, 20.0, 40.0):
        bounded.add({"end_to_end_ms": val})
    summary = bounded.stage_summary("end_to_end_ms")
    assert summary is not None
    assert summary.count == 2
    assert summary.mean == pytest.approx(30.0)
    assert summary.max == pytest.approx(40.0)


def test_inference_waste_stats_ratios_and_formatting():
    empty = InferenceWasteStats()
    assert empty.attempts_per_segment == 0.0
    assert empty.retry_rate == 0.0

    stats = InferenceWasteStats(
        segments=10,
        total_attempts=13,
        retry_count=3,
        timeout_count=2,
        late_completion_count=1,
        backlog_skip_count=1,
        validation_reject_count=2,
        empty_output_count=1,
    )
    payload = stats.to_dict()
    assert payload == {
        "segments": 10,
        "total_attempts": 13,
        "attempts_per_segment": 1.3,
        "retry_count": 3,
        "retry_rate": 0.3,
        "timeout_count": 2,
        "late_completion_count": 1,
        "skip_count": 0,
        "backlog_skip_count": 1,
        "validation_reject_count": 2,
        "empty_output_count": 1,
    }
    report = stats.format_report()
    assert "segments=10 total_attempts=13 attempts_per_segment=1.30" in report
    assert "retries=3 (30.0%)" in report
    assert "late_completions=1" in report
    assert "backlog_skips=1" in report
    assert "validation_rejects=2 empty_outputs=1" in report


def test_pipeline_telemetry_records_tasks_and_traces():
    telemetry = PipelineTelemetry()

    # 1. Clean translated task
    t1 = TranslationTask(np.zeros(1600, dtype=np.float32), (0.0, 0.1), latency_trace=_make_full_trace(trace_id="t1"))
    t1.translation = "你好"
    t1._translation_attempts = 1
    telemetry.record_task(t1)

    # 2. Retried task with validation reject + empty_output
    t2 = TranslationTask(
        np.zeros(1600, dtype=np.float32),
        (0.1, 0.2),
        latency_trace=_make_full_trace(trace_id="t2", retirement_wait=0.35),
    )
    t2.translation = "世界"
    t2._translation_attempts = 2
    t2.translation_retry_count = 1
    t2.translation_validation_rejected = True
    t2._attempt_validation = ["empty_output"]
    telemetry.record_task(t2)

    # 3. Timed-out task that completed late
    t3 = TranslationTask(np.zeros(1600, dtype=np.float32), (0.2, 0.3), latency_trace=_make_full_trace(trace_id="t3"))
    t3._translation_attempts = 1
    t3._translation_expired = True
    t3._completed_at = 25.0
    t3.translation_error = "translation_timeout"
    telemetry.record_task(t3)

    # 4. Backlog skipped task (0 attempts)
    t4 = TranslationTask(np.zeros(1600, dtype=np.float32), (0.3, 0.4), latency_trace=_make_full_trace(trace_id="t4"))
    t4._translation_attempts = 0
    t4.translation_error = "translation_backlog"
    telemetry.record_task(t4)

    # 5. Late completion detected via timeout_seconds
    t5 = TranslationTask(np.zeros(1600, dtype=np.float32), (0.4, 0.5), latency_trace=_make_full_trace(trace_id="t5"))
    t5._translation_attempts = 1
    t5._queued_monotonic = 100.0
    t5._completed_at = 112.0
    t5.translation = "晚到"
    telemetry.record_task(t5, timeout_seconds=10.0)

    # Extra standalone trace only
    telemetry.record_trace(_make_full_trace(trace_id="t6", retirement_wait=0.5))

    result = telemetry.to_dict()
    assert result["sample_count"] == 6
    for stage in PIPELINE_STAGE_METRICS:
        assert stage in result["stages"]
        assert result["stages"][stage]["count"] == 6
    assert result["stages"]["retirement_wait_ms"]["max"] == pytest.approx(500.0)

    waste = result["inference_waste"]
    assert waste["segments"] == 5
    assert waste["total_attempts"] == 5
    assert waste["attempts_per_segment"] == pytest.approx(1.0)
    assert waste["retry_count"] == 1
    assert waste["retry_rate"] == pytest.approx(0.2)
    assert waste["timeout_count"] == 1
    assert waste["late_completion_count"] == 2
    assert waste["backlog_skip_count"] == 1
    assert waste["validation_reject_count"] == 1
    assert waste["empty_output_count"] == 1

    report = telemetry.format_report()
    assert "Latency Breakdown (ms)" in report
    assert "Inference Waste Summary" in report


def test_load_request_log_telemetry_handles_missing_file(tmp_path):
    missing = tmp_path / "does_not_exist.jsonl"
    telemetry = load_request_log_telemetry(missing)
    data = telemetry.to_dict()
    assert data["sample_count"] == 0
    assert data["stages"] == {}
    assert data["inference_waste"]["segments"] == 0


def test_load_request_log_telemetry_aggregates_requests_and_skips(tmp_path):
    req_log = tmp_path / "translation_requests.jsonl"
    skip_log = tmp_path / "translation_skips.jsonl"

    request_lines = [
        # GPU snapshot should be ignored
        json.dumps({"type": "gpu_snapshot", "segment_id": 1, "util_pct": 85.0}),
        # Segment 1: attempt 1 fails validation with empty_output
        json.dumps({
            "type": "attempt",
            "segment_id": 1,
            "attempt": 1,
            "attempt_ms": 420.0,
            "queue_ms": 30.0,
            "validation": ["empty_output"],
            "failed": True,
            "error": "empty_output",
        }),
        # Segment 1: attempt 2 succeeds (retry)
        json.dumps({
            "type": "attempt",
            "segment_id": 1,
            "attempt": 2,
            "attempt_ms": 380.0,
            "queue_ms": 40.0,
            "validation": [],
            "failed": False,
            "error": None,
            "retirement_wait_ms": 95.0,
            "end_to_end_ms": 1450.0,
        }),
        # Segment 2: info mode timeout
        json.dumps({
            "segment_id": 2,
            "attempt": 1,
            "attempt_ms": 5000.0,
            "queue_ms": 120.0,
            "status": "failed",
            "error": "translation_timeout",
        }),
        # Segment 2: late completion explicitly marked
        json.dumps({
            "type": "attempt",
            "segment_id": 2,
            "attempt": 1,
            "attempt_ms": 5400.0,
            "queue_ms": 120.0,
            "validation": [],
            "failed": False,
            "error": None,
            "late_completion": True,
        }),
        # Corrupted JSON line should be skipped gracefully
        "{not valid json",
        "",
    ]
    req_log.write_text("\n".join(request_lines) + "\n", encoding="utf-8")

    skip_lines = [
        json.dumps({"segment_id": 3, "status": "translation_backlog", "queue_ms": 800.0}),
        json.dumps({"segment_id": 4, "status": "translation_timeout", "queue_ms": 10000.0}),
    ]
    skip_log.write_text("\n".join(skip_lines) + "\n", encoding="utf-8")

    telemetry = load_request_log_telemetry(req_log)
    data = telemetry.to_dict()

    # Stages aggregated from request + skip logs
    assert data["stages"]["translation_queue_ms"]["count"] == 6
    assert data["stages"]["translation_inference_ms"]["count"] == 4
    assert data["stages"]["translation_inference_ms"]["max"] == pytest.approx(5400.0)
    assert data["stages"]["retirement_wait_ms"]["count"] == 1
    assert data["stages"]["end_to_end_ms"]["count"] == 1

    waste = data["inference_waste"]
    assert waste["segments"] == 4
    assert waste["total_attempts"] == 4
    assert waste["attempts_per_segment"] == pytest.approx(1.0)
    assert waste["retry_count"] == 1
    assert waste["retry_rate"] == pytest.approx(0.25)
    assert waste["timeout_count"] == 2
    assert waste["late_completion_count"] == 1
    assert waste["backlog_skip_count"] == 1
    assert waste["validation_reject_count"] == 1
    assert waste["empty_output_count"] == 1

    report = telemetry.format_report()
    assert "translation_queue_ms" in report
    assert "translation_inference_ms" in report
    assert "backlog_skips=1" in report


def test_production_skip_retry_and_subtitle_event_contracts():
    """Guard against Astra-identified telemetry contract bugs:
    1. Production log_skip emits status='skipped' -> must NOT count as LLM attempt or backlog.
    2. Attempt 1 ReadTimeout followed by Attempt 2 success -> must NOT count as late completion.
    3. _skip(task, 'translation_backlog') sets translation_validation_rejected=True -> must NOT count as validation reject.
    4. Final subtitle events populate full stage breakdown including exporter_queue_ms and first_speech_to_delivery_ms.
    """
    from stream_translator_gpt.llm_translator import _skip

    telemetry = PipelineTelemetry()
    # 1. Production skipped entry
    telemetry.record_request_log_entry({"segment_id": 10, "status": "skipped", "queue_ms": None})
    assert telemetry.waste.segments == 1
    assert telemetry.waste.total_attempts == 0
    assert telemetry.waste.skip_count == 1
    assert telemetry.waste.backlog_skip_count == 0

    # 2. Normal retry after ReadTimeout is NOT a late completion
    telemetry.record_request_log_entry({
        "type": "attempt", "segment_id": 11, "attempt": 1,
        "attempt_ms": 3000.0, "queue_ms": 10.0, "error": "ReadTimeout",
    })
    telemetry.record_request_log_entry({
        "type": "attempt", "segment_id": 11, "attempt": 2,
        "attempt_ms": 400.0, "queue_ms": 10.0, "failed": False, "error": None,
    })
    assert telemetry.waste.timeout_count == 1
    assert telemetry.waste.retry_count == 1
    assert telemetry.waste.late_completion_count == 0

    # 3. Scheduler backlog skip must NOT be miscounted as validation reject
    skipped_task = TranslationTask(None, (0.0, 1.0))
    _skip(skipped_task, "translation_backlog")
    telemetry.record_task(skipped_task)
    assert telemetry.waste.backlog_skip_count == 1
    assert telemetry.waste.validation_reject_count == 0

    # 4. Final subtitle events feed full breakdown
    trace = _make_full_trace(trace_id="sub-1", retirement_wait=0.12)
    event = {"state": "final", "segment_id": 99, "latency_trace": trace.metrics()}
    ev_tel = PipelineTelemetry.from_subtitle_events([
        {"state": "provisional", "segment_id": 99, "latency_trace": trace.metrics()},
        event,
    ])
    ev_dict = ev_tel.to_dict()
    assert ev_dict["sample_count"] == 1
    assert "exporter_queue_ms" in ev_dict["stages"]
    assert "first_speech_to_delivery_ms" in ev_dict["stages"]
