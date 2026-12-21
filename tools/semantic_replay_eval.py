"""Score replayed subtitles against time-aligned semantic points."""

from __future__ import annotations

import argparse
from bisect import insort
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from statistics import mean
import sys


@dataclass
class SubtitleEvent:
    start: float
    end: float
    text: str
    original: str = ""
    delivered_at: float | None = None
    state: str = "final"
    segment_id: str | None = None


@dataclass
class SemanticPoint:
    id: str
    audio_start: float
    audio_end: float
    source: str = ""
    meaning: str = ""
    required_all: list[str] = field(default_factory=list)
    required_any: list[str] = field(default_factory=list)
    forbidden_any: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)


FORMATS = ("auto", "segments_jsonl", "benchmark_json", "srt")
STATUSES = ("correct", "partial", "wrong", "missed")
LATENCIES = ("final_latency_s", "after_speech_latency_s", "first_readable_latency_s")
TIMESTAMP = r"\d+:\d{2}:\d{2}[,.]\d{1,3}"
TIME_RANGE = re.compile(rf"^({TIMESTAMP})\s*(?:-->|->|→)\s*({TIMESTAMP})(?:\s+.*)?$")


def _seconds(timestamp):
    hours, minutes, seconds = timestamp.replace(",", ".").split(":")
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def _range(line):
    match = TIME_RANGE.fullmatch(line.strip())
    if match is None:
        raise ValueError(f"Invalid subtitle time range: {line!r}")
    return tuple(map(_seconds, match.groups()))


def _json_lines(content):
    return [json.loads(line) for line in content.splitlines() if line.strip()]


def _segment(row):
    end = float(row["end"])
    latency = row.get("latency") or {}
    total = latency.get("total_latency_ms")
    delivered = latency.get("subtitle_delivered_at")
    if total is not None:
        delivered = end + float(total) / 1000
    original = row.get("assembled_japanese") or row.get("normalized_asr") or ""
    return SubtitleEvent(
        start=float(row["start"]), end=end,
        text=row.get("final_translation") or original,
        original=original,
        delivered_at=float(delivered) if delivered is not None else end,
        state=row.get("state", "final"), segment_id=row.get("segment_id"),
    )


def _benchmark_event(row):
    if row.get("start") is not None and row.get("end") is not None:
        start, end = float(row["start"]), float(row["end"])
    else:
        start, end = _range(row["timestamp"])
    text = row.get("text") or ""
    return SubtitleEvent(start, end, text, original=text, segment_id=row.get("trace_id"))


def _srt_events(content):
    content = content.replace("\r\n", "\n").replace("\r", "\n")
    for block in re.split(r"\n(?:[ \t]*\n)+", content.strip()):
        if not block.strip():
            continue
        cue_id, timing, *lines = block.split("\n")
        if not cue_id.strip().isdecimal():
            raise ValueError(f"Invalid SRT cue index: {cue_id!r}")
        start, end = _range(timing)
        text = "\n".join(lines)
        yield SubtitleEvent(start, end, text, original=text, segment_id=cue_id.strip())


def _detect_format(path, content):
    suffix = path.suffix.lower()
    if suffix == ".srt":
        return "srt"
    if suffix == ".jsonl":
        return "segments_jsonl"
    lines = content.lstrip().splitlines()
    if len(lines) > 1 and TIME_RANGE.fullmatch(lines[1].strip()):
        return "srt"
    try:
        document = json.loads(content)
    except json.JSONDecodeError:
        return "segments_jsonl"
    if isinstance(document, dict) and "transcripts" in document:
        return "benchmark_json"
    return "segments_jsonl"


def _read_input(path):
    data = Path(path).read_bytes()
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    return data.decode(encoding)


def load_subtitle_events(path, format="auto"):
    """Read system output into subtitle events, retaining replay state."""
    path = Path(path)
    content = _read_input(path)
    if format == "auto":
        format = _detect_format(path, content)
    if format == "segments_jsonl":
        return [_segment(row) for row in _json_lines(content)]
    if format == "benchmark_json":
        return [_benchmark_event(row) for row in json.loads(content)["transcripts"]]
    if format == "srt":
        return list(_srt_events(content))
    raise ValueError(f"Unknown subtitle format: {format}")


def load_semantic_points(path):
    """Read a JSON array, a single JSON point, or one point per JSONL line."""
    content = _read_input(path)
    try:
        items = json.loads(content)
    except json.JSONDecodeError:
        items = _json_lines(content)
    if isinstance(items, dict):
        items = items.get("points", [items])
    points = [SemanticPoint(**item) for item in items]
    for point in points:
        _validate_matchers(point)
    return points


def _validate_matchers(point):
    if not (point.required_all or point.required_any):
        raise ValueError(f"Semantic point {point.id!r} needs required_all or required_any matchers")


def _matcher(pattern):
    if pattern.startswith("re:"):
        return re.compile(pattern[3:]).search
    return lambda text: pattern in text


def _classify(text, matchers):
    if not text.strip():
        return "missed"
    required_all, required_any, forbidden_any = matchers
    if any(match(text) for match in forbidden_any):
        return "wrong"
    all_matches = [bool(match(text)) for match in required_all]
    any_matches = any(match(text) for match in required_any)
    if all(all_matches) and (not required_any or any_matches):
        return "correct"
    return "partial" if any(all_matches) or any_matches else "wrong"


def _delivery(event):
    return event.end if event.delivered_at is None else event.delivered_at


def _first_correct_delivery(events, text_field, matchers):
    parts = []
    for index, event in sorted(enumerate(events), key=lambda pair: _delivery(pair[1])):
        insort(parts, (index, getattr(event, text_field)))
        if _classify("\n".join(text for _, text in parts), matchers) == "correct":
            return _delivery(event)
    return None


def _counts(results):
    counts = {status: 0 for status in STATUSES}
    for result in results:
        counts[result["status"]] += 1
    total = len(results)
    return dict(counts, total=total, accuracy_rate=counts["correct"] / total if total else 0.0)


def _latency_stats(values):
    if not values:
        return dict(mean=None, p50=None, p95=None)
    values = sorted(values)

    def percentile(fraction):
        rank = (len(values) - 1) * fraction
        lower = int(rank)
        upper = min(lower + 1, len(values) - 1)
        return values[lower] + (rank - lower) * (values[upper] - values[lower])

    return dict(mean=mean(values), p50=percentile(0.5), p95=percentile(0.95))


def evaluate_points(points, events, *, window_pad_before=0.5, window_pad_after=2.5,
                    text_field="text"):
    """Score inclusive overlaps in subtitle time order and time prefixes by delivery.

    A nonempty window with no required hits is wrong. Some hits give partial
    credit unless a forbidden pattern matches. Empty windows are missed.
    First-readable timing is available even if the final score is incorrect.
    """
    if text_field not in {"text", "original"}:
        raise ValueError(f"Unknown subtitle text field: {text_field}")
    events = sorted(events, key=lambda event: (event.start, event.end))
    results = []
    tagged = {}
    for point in points:
        _validate_matchers(point)
        matchers = tuple(
            [_matcher(pattern) for pattern in patterns]
            for patterns in (point.required_all, point.required_any, point.forbidden_any)
        )
        overlapping = [
            event for event in events
            if event.state != "cancelled"
            and event.end >= point.audio_start - window_pad_before
            and event.start <= point.audio_end + window_pad_after
        ]
        finals = [event for event in overlapping if event.state != "provisional"]
        combined = "\n".join(getattr(event, text_field) for event in finals)
        status = _classify(combined, matchers)
        result = dict(id=point.id, status=status, matched_text=combined, tags=point.tags,
                      final_latency_s=None, after_speech_latency_s=None,
                      first_readable_latency_s=None)
        readable = _first_correct_delivery(overlapping, text_field, matchers)
        delivered = _first_correct_delivery(finals, text_field, matchers)
        if delivered is not None:
            readable = delivered if readable is None else min(readable, delivered)
        if status == "correct":
            result["final_latency_s"] = delivered - point.audio_start
            result["after_speech_latency_s"] = delivered - point.audio_end
        if readable is not None:
            result["first_readable_latency_s"] = readable - point.audio_start
        results.append(result)
        for tag in dict.fromkeys(point.tags):
            tagged.setdefault(tag, []).append(result)
    summary = _counts(results)
    summary["missed_rate"] = summary["missed"] / len(results) if results else 0.0
    for name in LATENCIES:
        summary[name] = _latency_stats([r[name] for r in results if r[name] is not None])
    summary["by_tag"] = {tag: _counts(group) for tag, group in tagged.items()}
    return dict(summary=summary, points=results)


def compare_runs(baseline_report, candidate_report):
    """Compare summary scores and latency for points correct in both reports."""
    baseline = {r["id"]: r for r in baseline_report["points"] if r["status"] == "correct"}
    candidate = {r["id"]: r for r in candidate_report["points"] if r["status"] == "correct"}
    shared = baseline.keys() & candidate.keys()
    deltas = []
    for point_id in sorted(shared):
        before = baseline[point_id]["final_latency_s"]
        after = candidate[point_id]["final_latency_s"]
        if before is not None and after is not None:
            deltas.append(after - before)
    return dict(
        delta={
            key: candidate_report["summary"][key] - baseline_report["summary"][key]
            for key in (*STATUSES, "accuracy_rate")
        },
        shared_correct_count=len(shared),
        mean_final_latency_delta_s=mean(deltas) if deltas else None,
        earlier_count=sum(delta < 0 for delta in deltas),
        later_count=sum(delta > 0 for delta in deltas),
        regressions=sorted(baseline.keys() - candidate.keys()),
        improvements=sorted(candidate.keys() - baseline.keys()),
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    evaluate = subcommands.add_parser("eval")
    evaluate.add_argument("--spec", required=True, type=Path)
    evaluate.add_argument("--input", required=True, type=Path)
    evaluate.add_argument("--format", choices=FORMATS, default="auto")
    evaluate.add_argument("--text-field", choices=("text", "original"), default="text")
    evaluate.add_argument("--pad-before", type=float, default=0.5)
    evaluate.add_argument("--pad-after", type=float, default=2.5)
    compare = subcommands.add_parser("compare")
    compare.add_argument("--baseline", required=True, type=Path)
    compare.add_argument("--candidate", required=True, type=Path)
    for command in (evaluate, compare):
        command.add_argument("--out", type=Path)
    args = parser.parse_args(argv)

    try:
        return _run_command(args)
    except (OSError, ValueError, KeyError, TypeError, re.error, UnicodeDecodeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


def _run_command(args):
    if args.command == "eval":
        report = evaluate_points(
            load_semantic_points(args.spec), load_subtitle_events(args.input, args.format),
            text_field=args.text_field, window_pad_before=args.pad_before,
            window_pad_after=args.pad_after,
        )
        summary = report["summary"]
        counts = ", ".join(f"{summary[status]} {status}" for status in STATUSES)
        message = f"{summary['total']} points: {counts} ({summary['accuracy_rate']:.1%} accuracy)"
    else:
        report = compare_runs(json.loads(_read_input(args.baseline)),
                              json.loads(_read_input(args.candidate)))
        message = (
            f"Accuracy change {report['delta']['accuracy_rate'] * 100:+.1f} percentage points, "
            f"{report['shared_correct_count']} shared correct, "
            f"{len(report['regressions'])} regressions, {len(report['improvements'])} improvements"
        )
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")
    print(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
