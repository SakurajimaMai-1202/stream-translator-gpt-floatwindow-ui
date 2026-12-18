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


SKIP_REASONS = {"translation_backlog", "circuit_open"}
URL = re.compile(r"""[a-z][a-z0-9+.-]*://[^\s<>"']+""", re.IGNORECASE)


def _sensitive_values(args):
    values = set()
    for index, arg in enumerate(args):
        if not arg.startswith("--"):
            continue
        name, equals, value = arg[2:].partition("=")
        name = name.lower().replace("-", "_")
        sensitive = (
            name.endswith(("_key", "_token")) or "webhook" in name
            or (name.endswith("_url") and name.startswith(("cqhttp", "telegram", "discord")))
        )
        if not sensitive:
            continue
        if not equals and index + 1 < len(args):
            value = args[index + 1]
        if value and (equals or not value.startswith("--")):
            values.add(value)
    return sorted(values, key=len, reverse=True)


def _scrub_diagnostics(text, sensitive_values):
    text = ANSI_ESCAPE.sub("", text)

    def redact_url(match):
        url = match[0]
        scheme, _, rest = url.partition("://")
        authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
        host = authority.rsplit("@", 1)[-1]
        if (host.lower() == "api.telegram.org" or "/webhooks/" in url.lower()):
            return "***"
        if "@" in authority or "?" in url or "#" in url:
            return f"{scheme}://{host}/***"
        return url

    # Replace explicit values first, including endpoints recorded as arguments.
    if sensitive_values:
        pattern = "|".join(re.escape(value) for value in sensitive_values)
        text = re.sub(pattern, "***", text)
    return URL.sub(redact_url, text)


def _percentile(sorted_values, fraction):
    position = (len(sorted_values) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    return sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * (position - lower)


def _numeric(value):
    return type(value) in (int, float) and math.isfinite(value)


def aggregate_report(stdout, stderr, *, translation_requested=False, sensitive_values=()):
    """Summarize structured events and correlate timed translation intervals."""
    info_lines = [
        line.strip()
        for diagnostic in (stderr, _non_event_stdout(stdout))
        for line in _scrub_diagnostics(diagnostic, sensitive_values).splitlines()
        if line.lstrip().startswith(("[INFO]", "[ERROR]"))
    ]
    assembler_times = {}
    for line in stderr.splitlines():
        line = ANSI_ESCAPE.sub("", line).strip()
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
        reason = event.get("translation_error")
        reason = _scrub_diagnostics(reason, sensitive_values) if isinstance(reason, str) else None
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
        if reason in SKIP_REASONS:
            skipped[reason] += 1
        elif status in ("failed", "timeout"):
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


def _non_event_stdout(stdout):
    return "\n".join(line for line in stdout.splitlines() if not line.startswith(EVENT_PREFIX))


def _engine_child(args):
    # The standalone parser does not expose this internal option in this checkout.
    from functools import partial

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from stream_translator_gpt import main as engine

    if "--realtime_processing" in args:
        args = [arg for arg in args if arg != "--realtime_processing"]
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
        engine_args = [arg for arg in args[separator + 1:] if arg != "--realtime_processing"]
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
    sensitive_values = _sensitive_values(engine_args)
    env = {
        **os.environ,
        "PYTHONIOENCODING": "utf-8",
        "STREAM_TRANSLATOR_STRUCTURED_ORIGINAL": "1",
    }
    env.pop("STREAM_TRANSLATOR_STOP_ON_EOF", None)
    translation_requested = any(
        arg == "--translation_prompt" or arg.startswith("--translation_prompt=") for arg in engine_args
    )
    for index in range(1, options.repeat + 1):
        srt = report_path.with_name(f"{report_path.stem}.run-{index}.srt")
        if srt.resolve() in (media_path, report_path):
            parser.error("SRT 路徑與媒體或報告路徑重疊")
        command = [
            sys.executable, str(Path(__file__).resolve()), "--engine-child",
            str(media_path), *engine_args, "--realtime_processing",
            "--emit_json_events", "--output_file_path", str(srt),
        ]
        started = time.perf_counter()
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
            env=env,
        )
        wall_time = time.perf_counter() - started
        run = aggregate_report(
            result.stdout, result.stderr, translation_requested=translation_requested,
            sensitive_values=sensitive_values,
        )
        run.update(run=index, wall_time_seconds=wall_time, srt_path=str(srt), exit_code=result.returncode)
        if result.returncode or not run["counts"]["originals"]:
            run["stderr_tail"] = _scrub_diagnostics(result.stderr, sensitive_values)[-4000:]
            run["stdout_tail"] = _scrub_diagnostics(_non_event_stdout(result.stdout), sensitive_values)[-4000:]
        runs.append(run)
        report_path.write_text(json.dumps({"runs": runs}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        counts = run["counts"]
        print(f"第 {index} 次｜原文 {counts['originals']}｜譯文 {counts['translations']}｜"
              f"{wall_time:.1f} 秒｜結束代碼 {result.returncode}")
    print(f"報告 {report_path}")
    return int(any(run["exit_code"] for run in runs))


if __name__ == "__main__":
    raise SystemExit(main())
