import json
import runpy
from types import SimpleNamespace
from unittest.mock import Mock
from pathlib import Path


replay = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "tools" / "pipeline_replay.py")
)
aggregate_report = replay["aggregate_report"]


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
        dict(event_seq=5, segment_id=3, original="three", translation_status="timeout",
             translation_error="translation_timeout"),
        dict(event_seq=6, segment_id=4, original="four", translation_status="failed",
             translation_error="translation_backlog"),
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
        "failed_by_reason": {"translation_timeout": 1},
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


def test_replay_failure_redacts_diagnostics_and_prepares_child(monkeypatch):
    media = Path(__file__)
    report_path = media.with_name("replay.json")
    write_report = Mock()
    monkeypatch.setattr(Path, "write_text", write_report)
    monkeypatch.setenv("STREAM_TRANSLATOR_STOP_ON_EOF", "1")
    result = SimpleNamespace(
        returncode=1,
        stdout="[INFO] api-secret\n[ERROR] https://user:password@example.org/path?token=query-secret",
        stderr="[WARNING] https://api.telegram.org/bottelegram-secret/sendMessage http://cq.example/private-path",
    )
    run = Mock(return_value=result)
    monkeypatch.setattr(replay["subprocess"], "run", run)
    assert replay["main"]([
        str(media), "--report", str(report_path), "--",
        "--openai_api_key=api-secret", "--cqhttp_url", "http://cq.example/private-path",
        "--realtime_processing", "--realtime_processing",
    ]) == 1
    assert run.call_args.args[0].count("--realtime_processing") == 1
    assert "STREAM_TRANSLATOR_STOP_ON_EOF" not in run.call_args.kwargs["env"]
    assert replay["os"].environ["STREAM_TRANSLATOR_STOP_ON_EOF"] == "1"
    report = write_report.call_args.args[0]
    for secret in ("api-secret", "user:password", "query-secret", "telegram-secret", "private-path"):
        assert secret not in report
    failure = json.loads(report)["runs"][0]
    assert failure["info_lines"] == ["[INFO] ***", "[ERROR] https://example.org/***"]
    assert "[ERROR]" in failure["stdout_tail"]
    assert "[WARNING]" in failure["stderr_tail"]


def test_report_classifies_exported_translation_errors(monkeypatch):
    from queue import SimpleQueue

    from stream_translator_gpt import result_exporter
    from stream_translator_gpt.common import TranslationTask

    events = []
    monkeypatch.setattr(result_exporter, "emit_subtitle_event", events.append)
    exporter = result_exporter.ResultExporter(
        cqhttp_url=None, cqhttp_token=None, discord_webhook_url=None,
        telegram_token=None, telegram_chat_id=None, output_file_path=None,
        proxy=None, output_whisper_result=False, output_timestamps=False,
        emit_json_events=True,
    )
    tasks = SimpleQueue()
    reasons = ["translation_backlog", "circuit_open", "translation_timeout"]
    for index, reason in enumerate(reasons):
        task = TranslationTask(None, (index, index + 1))
        task.segment_id = index
        task.transcript = reason
        task.translation_failed = True
        task.translation_error = reason
        task._translation_expired = reason == "translation_timeout"
        tasks.put(task)
    tasks.put(None)
    exporter.loop(tasks)
    assert [event["translation_error"] for event in events] == reasons
    assert [event["translation_status"] for event in events] == ["failed", "failed", "timeout"]
    stdout = "\n".join(replay["EVENT_PREFIX"] + json.dumps(event) for event in events)
    counts = aggregate_report(stdout, "", translation_requested=True)["counts"]
    assert counts["skipped_by_reason"] == {"translation_backlog": 1, "circuit_open": 1}
    assert counts["failed_by_reason"] == {"translation_timeout": 1}
