"""Replay local media through the standalone engine at real-time pace.

From stream-translator-gpt, using the engine's Python environment:

    python tools/pipeline_replay.py clip.wav --repeat 2 --report replay.json -- --openai_base_url http://192.168.1.10:8080/v1 --openai_api_key local --gpt_model local-model --translation_prompt "Translate to Traditional Chinese"

Arguments after -- go to the engine. Each run writes its own SRT alongside
the JSON report. ASR-only runs can omit the translation arguments.
Concurrency covers translation intervals recoverable from event timestamps
or assembler logs and trace durations. The engine may only report a generic
failure status; untranslated segments without a reason count as unspecified
skips when translation was requested.
"""
import argparse
from collections import Counter, defaultdict
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time


EVENT_PREFIX = "__ST_SUBTITLE_EVENT__"
ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
ASSEMBLER_EMIT = re.compile(r"^\[Assembler\] trace=(\S+) at=(\d+\.\d+)\b")


def _percentile(sorted_values, fraction):
    position = (len(sorted_values) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    return sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * (position - lower)


def _numeric(value):
    return type(value) in (int, float) and math.isfinite(value)


def aggregate_report(stdout, stderr, *, translation_requested=False):
    """Summarize structured events and correlate timed translation intervals."""
    info_lines = []
    assembler_times = {}
    for line in stderr.splitlines():
        line = ANSI_ESCAPE.sub("", line).strip()
        if line.startswith("[INFO]"):
            info_lines.append(line)
        match = ASSEMBLER_EMIT.match(line)
        if match:
            assembler_times[match[1]] = float(match[2])

    samples = defaultdict(list)
    originals, translations = set(), set()
    outcomes = {}
    skipped, failed = Counter(), Counter()
    intervals = []
    timed_translations = 0
    sequences = set()
    malformed = 0
    for line_number, line in enumerate(stdout.splitlines()):
        if not line.startswith(EVENT_PREFIX):
            continue
        try:
            event = json.loads(line[len(EVENT_PREFIX):])
        except ValueError:
            malformed += 1
            continue
        if not isinstance(event, dict):
            malformed += 1
            continue

        seq = event.get("event_seq")
        if type(seq) is int and seq > 0:
            sequences.add(seq)
        segment = event.get("segment_id")
        key = ("segment", segment) if isinstance(segment, (str, int)) else ("line", line_number)
        if event.get("original"):
            originals.add(key)
        if event.get("translated"):
            translations.add(key)

        trace = event.get("latency_trace") or {}
        metrics = {**event, **trace}
        for name, value in metrics.items():
            if name.endswith("_ms") and _numeric(value):
                samples[name].append(value)

        status = event.get("translation_status")
        reason = event.get("translation_reason") or event.get("translation_error")
        if status or reason or trace:
            outcomes[key] = (status, reason)

        start = metrics.get("translation_started_at")
        end = metrics.get("translation_finished_at")
        duration = metrics.get("translation_inference_ms")
        if _numeric(duration):
            timed_translations += 1
        if not _numeric(start) and _numeric(duration):
            emitted = assembler_times.get(metrics.get("trace_id"))
            queued_ms = metrics.get("translation_queue_ms")
            if emitted is not None and _numeric(queued_ms):
                start = emitted + queued_ms / 1000
        if not _numeric(end) and _numeric(start) and _numeric(duration):
            end = start + duration / 1000
        if _numeric(start) and _numeric(end) and end > start:
            intervals.extend(((start, 1), (end, -1)))

    for key in (originals | outcomes.keys()) - translations:
        status, reason = outcomes.get(key, (None, None))
        if status in ("failed", "timeout"):
            failed[reason or status] += 1
        elif status == "skipped" or translation_requested:
            skipped[reason or status or "unspecified"] += 1

    peak = active = 0
    for _, delta in sorted(intervals):
        active += delta
        peak = max(peak, active)
    latency = {}
    for name, values in sorted(samples.items()):
        values.sort()
        latency[name] = {
            "p50": _percentile(values, 0.50),
            "p95": _percentile(values, 0.95),
            "max": values[-1],
        }
    return {
        "counts": {
            "originals": len(originals),
            "translations": len(translations),
            "skipped_by_reason": dict(skipped),
            "failed_by_reason": dict(failed),
            "event_seq_gaps": max(sequences, default=0) - len(sequences),
            "malformed_events": malformed,
        },
        "latency_ms": latency,
        "translation_concurrency_observed": peak if intervals else None,
        "translation_intervals_observed": len(intervals) // 2,
        "translations_with_timing": timed_translations,
        "info_lines": info_lines,
    }


def _engine_child(args):
    # The standalone parser does not expose this internal option in this checkout.
    from functools import partial

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from stream_translator_gpt import main as engine

    if "--realtime_processing" in args:
        args.remove("--realtime_processing")
        engine.main = partial(engine.main, realtime_processing=True)
        run_preloaded = engine.run_preloaded_cli

        def run_paced_preloaded(url, options):
            return run_preloaded(url, {**options, "realtime_processing": True})

        engine.run_preloaded_cli = run_paced_preloaded
    sys.argv[1:] = args
    return engine.cli()


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["--engine-child"]:
        return _engine_child(args[1:])
    engine_args = []
    if "--" in args:
        separator = args.index("--")
        engine_args = args[separator + 1:]
        args = args[:separator]

    parser = argparse.ArgumentParser(description="以即時速度重播本機媒體並產生統計報告")
    parser.add_argument("media", type=Path)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--report", type=Path, default=Path("replay.json"))
    options = parser.parse_args(args)
    if options.repeat < 1:
        parser.error("--repeat 必須大於零")
    if not options.media.is_file():
        parser.error("找不到本機媒體檔案")

    report_path = options.report.resolve()
    media_path = options.media.resolve()
    if report_path == media_path:
        parser.error("報告路徑與媒體路徑重疊")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    runs = []
    translation_requested = any(
        arg == "--translation_prompt" or arg.startswith("--translation_prompt=") for arg in engine_args
    )
    for index in range(1, options.repeat + 1):
        srt = report_path.with_name(f"{report_path.stem}.run-{index}.srt")
        if srt.resolve() in (media_path, report_path):
            parser.error("SRT 路徑與媒體或報告路徑重疊")
        if report_path == options.media.resolve():
            parser.error("報告路徑與媒體路徑重疊")
        command = [
            sys.executable, str(Path(__file__).resolve()), "--engine-child",
            str(media_path), *engine_args, "--realtime_processing",
            "--emit_json_events", "--output_file_path", str(srt),
        ]
        started = time.perf_counter()
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
            env={
                **os.environ,
                "PYTHONIOENCODING": "utf-8",
                "STREAM_TRANSLATOR_STRUCTURED_ORIGINAL": "1",
            },
        )
        wall_time = time.perf_counter() - started
        run = aggregate_report(result.stdout, result.stderr, translation_requested=translation_requested)
        run.update(run=index, wall_time_seconds=wall_time, srt_path=str(srt), exit_code=result.returncode)
        if result.returncode or not run["counts"]["originals"]:
            run["stderr_tail"] = result.stderr[-4000:]
        runs.append(run)
        report_path.write_text(json.dumps({"runs": runs}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        counts = run["counts"]
        print(f"第 {index} 次｜原文 {counts['originals']}｜譯文 {counts['translations']}｜"
              f"{wall_time:.1f} 秒｜結束代碼 {result.returncode}")
    print(f"報告 {report_path}")
    return int(any(run["exit_code"] for run in runs))


if __name__ == "__main__":
    raise SystemExit(main())
