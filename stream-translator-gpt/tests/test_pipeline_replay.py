import json
import runpy
from pathlib import Path


aggregate_report = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "tools" / "pipeline_replay.py")
)["aggregate_report"]


def test_aggregate_replay_transcript():
    trace = {
        "trace_id": "a", "asr_decode_ms": 10, "asr_queue_ms": 2,
        "assembler_wait_ms": 3, "translation_queue_ms": 100,
        "translation_inference_ms": 300, "retirement_wait_ms": 4,
        "exporter_queue_ms": 5,
    }
    events = [
        dict(event_seq=1, segment_id=1, original="one"),
        dict(event_seq=2, segment_id=1, original="one", translated="first",
             total_latency_ms=500, asr_decode_ms=10, latency_trace=trace),
        dict(event_seq=4, segment_id=2, original="two", translated="second",
             total_latency_ms=700, latency_trace=dict(trace, trace_id="b", asr_decode_ms=30)),
        dict(event_seq=5, segment_id=3, original="three", translation_status="timeout"),
        dict(event_seq=6, segment_id=4, original="four", translation_status="skipped",
             translation_reason="translation_backlog"),
    ]
    stdout = "legacy text\n" + "\n".join("__ST_SUBTITLE_EVENT__" + json.dumps(event) for event in events)
    stderr = (
        "[Assembler] trace=a at=30.000000 range=0.000:1.000\n"
        "[Assembler] trace=b at=30.200000 range=1.000:2.000\n"
        "\x1b[32m[INFO]\x1b[0m wait summary\n[WARNING] example\n"
    )
    report = aggregate_report(stdout, stderr, translation_requested=True)
    assert report["counts"] == {
        "originals": 4, "translations": 2, "event_seq_gaps": 1, "malformed_events": 0,
        "failed_by_reason": {"timeout": 1},
        "skipped_by_reason": {"translation_backlog": 1},
    }
    assert report["latency_ms"]["asr_decode_ms"] == {"p50": 20, "p95": 29, "max": 30}
    assert report["latency_ms"]["total_latency_ms"] == {"p50": 600, "p95": 690, "max": 700}
    for field in trace.keys() - {"trace_id"}:
        assert field in report["latency_ms"]
    assert report["translation_concurrency_observed"] == 2
    assert report["info_lines"] == ["[INFO] wait summary"]


def test_asr_only_and_malformed_event():
    report = aggregate_report(
        '__ST_SUBTITLE_EVENT__{"event_seq":1,"original":"one","asr_latency_ms":12}\n'
        '__ST_SUBTITLE_EVENT__{broken',
        "",
    )
    assert report["counts"]["originals"] == 1
    assert report["counts"]["skipped_by_reason"] == {}
    assert report["counts"]["malformed_events"] == 1
    assert report["translation_concurrency_observed"] is None
