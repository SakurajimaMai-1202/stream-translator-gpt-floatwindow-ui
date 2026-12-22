from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
import json
import math
from pathlib import Path
from typing import Any, Mapping


PIPELINE_STAGE_METRICS = (
    "speech_to_slice_ms",
    "asr_queue_ms",
    "asr_inference_ms",
    "assembler_wait_ms",
    "translation_queue_ms",
    "translation_inference_ms",
    "retirement_wait_ms",
    "exporter_queue_ms",
    "end_to_end_ms",
    "first_speech_to_delivery_ms",
)

TRACKED_LATENCY_METRICS = (
    "capture_wait_ms",
    "speech_to_slice_ms",
    "audio_duration_ms",
    "asr_queue_ms",
    "asr_inference_ms",
    "asr_realtime_factor",
    "assembler_wait_ms",
    "translation_queue_ms",
    "translation_inference_ms",
    "retirement_wait_ms",
    "exporter_queue_ms",
    "delivery_ms",
    "end_to_end_ms",
    "first_speech_to_delivery_ms",
    "speech_end_to_final_delivery_ms",
    "asr_queue_audio_seconds",
    "asr_queue_oldest_wait_ms",
    "asr_queue_depth",
)


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * percentile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


class LatencyWindow:
    """Small in-process diagnostic window; it never stores audio or subtitle text."""

    def __init__(self, maxlen: int = 50):
        self.maxlen = max(1, int(maxlen))
        self.sample_count = 0
        self._values: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=self.maxlen))

    def add(self, metrics: dict) -> None:
        self.sample_count += 1
        for name in TRACKED_LATENCY_METRICS:
            value = metrics.get(name)
            if _is_finite_number(value):
                self._values[name].append(float(value))

    def snapshot(self) -> dict:
        result = {
            "sample_count": self.sample_count,
            "window_size": min(self.sample_count, self.maxlen),
            "max_window_size": self.maxlen,
            "metrics": {},
        }
        for name in TRACKED_LATENCY_METRICS:
            values = list(self._values.get(name, ()))
            if not values:
                continue
            result["metrics"][name] = {
                "latest": round(values[-1], 3),
                "p50": round(_percentile(values, 0.50), 3),
                "p95": round(_percentile(values, 0.95), 3),
            }
        return result


@dataclass(frozen=True)
class StageLatencySummary:
    """Aggregated percentile and summary statistics for one pipeline stage."""

    count: int
    mean: float
    p50: float
    p95: float
    p99: float
    max: float

    def to_dict(self) -> dict[str, int | float]:
        return {
            "count": self.count,
            "mean": round(self.mean, 3),
            "p50": round(self.p50, 3),
            "p95": round(self.p95, 3),
            "p99": round(self.p99, 3),
            "max": round(self.max, 3),
        }


class LatencyBreakdown:
    """Collects per-stage pipeline latency samples and computes P50/P95/P99/mean/max/count."""

    def __init__(self, stages: tuple[str, ...] = PIPELINE_STAGE_METRICS, *, maxlen: int | None = None):
        self.stages = tuple(stages)
        self.maxlen = max(1, int(maxlen)) if maxlen is not None else None
        self.sample_count = 0
        self._values: dict[str, deque[float]] = defaultdict(
            lambda: deque(maxlen=self.maxlen) if self.maxlen is not None else deque()
        )

    def add(self, metrics: Mapping[str, Any]) -> None:
        recorded_any = False
        for name in self.stages:
            value = metrics.get(name)
            if _is_finite_number(value):
                self._values[name].append(float(value))
                recorded_any = True
        if recorded_any:
            self.sample_count += 1

    def add_trace(self, trace: Any) -> None:
        if trace is None:
            return
        metrics = trace.metrics() if hasattr(trace, "metrics") else trace
        if isinstance(metrics, Mapping):
            self.add(metrics)

    def stage_summary(self, stage: str) -> StageLatencySummary | None:
        values = list(self._values.get(stage, ()))
        if not values:
            return None
        return StageLatencySummary(
            count=len(values),
            mean=sum(values) / len(values),
            p50=_percentile(values, 0.50),
            p95=_percentile(values, 0.95),
            p99=_percentile(values, 0.99),
            max=max(values),
        )

    def summaries(self) -> dict[str, StageLatencySummary]:
        result: dict[str, StageLatencySummary] = {}
        for name in self.stages:
            summary = self.stage_summary(name)
            if summary is not None:
                result[name] = summary
        return result

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_count": self.sample_count,
            "stages": {
                name: summary.to_dict()
                for name, summary in self.summaries().items()
            },
        }

    def format_report(self) -> str:
        lines = [f"Latency Breakdown (ms) [samples={self.sample_count}]"]
        stage_summaries = self.summaries()
        if not stage_summaries:
            lines.append("  (no latency samples)")
            return "\n".join(lines)
        header = f"  {'Stage':<26} {'Count':>6} {'Mean':>8} {'P50':>8} {'P95':>8} {'P99':>8} {'Max':>8}"
        lines.append(header)
        for name, summary in stage_summaries.items():
            lines.append(
                f"  {name:<26} {summary.count:>6d} "
                f"{summary.mean:>8.1f} {summary.p50:>8.1f} "
                f"{summary.p95:>8.1f} {summary.p99:>8.1f} {summary.max:>8.1f}"
            )
        return "\n".join(lines)


@dataclass
class InferenceWasteStats:
    """Tracks translation retries, timeouts, late completions, skips, and rejected/empty outputs."""

    segments: int = 0
    total_attempts: int = 0
    retry_count: int = 0
    timeout_count: int = 0
    late_completion_count: int = 0
    skip_count: int = 0
    backlog_skip_count: int = 0
    validation_reject_count: int = 0
    empty_output_count: int = 0

    @property
    def attempts_per_segment(self) -> float:
        if self.segments <= 0:
            return 0.0
        return self.total_attempts / self.segments

    @property
    def retry_rate(self) -> float:
        if self.segments <= 0:
            return 0.0
        return self.retry_count / self.segments

    def to_dict(self) -> dict[str, int | float]:
        return {
            "segments": self.segments,
            "total_attempts": self.total_attempts,
            "attempts_per_segment": round(self.attempts_per_segment, 4),
            "retry_count": self.retry_count,
            "retry_rate": round(self.retry_rate, 4),
            "timeout_count": self.timeout_count,
            "late_completion_count": self.late_completion_count,
            "skip_count": self.skip_count,
            "backlog_skip_count": self.backlog_skip_count,
            "validation_reject_count": self.validation_reject_count,
            "empty_output_count": self.empty_output_count,
        }

    def format_report(self) -> str:
        return "\n".join([
            "Inference Waste Summary",
            (
                f"  segments={self.segments} "
                f"total_attempts={self.total_attempts} "
                f"attempts_per_segment={self.attempts_per_segment:.2f}"
            ),
            (
                f"  retries={self.retry_count} ({self.retry_rate * 100:.1f}%) "
                f"timeouts={self.timeout_count} "
                f"late_completions={self.late_completion_count} "
                f"skips={self.skip_count} "
                f"backlog_skips={self.backlog_skip_count}"
            ),
            (
                f"  validation_rejects={self.validation_reject_count} "
                f"empty_outputs={self.empty_output_count}"
            ),
        ])


def _is_timeout_label(label: str | None) -> bool:
    if not label:
        return False
    lowered = str(label).strip().lower()
    return "timeout" in lowered or "timed_out" in lowered


def _is_backlog_label(label: str | None) -> bool:
    if not label:
        return False
    lowered = str(label).strip().lower()
    return "backlog" in lowered


def _is_late_completion_label(label: str | None) -> bool:
    if not label:
        return False
    lowered = str(label).strip().lower()
    return lowered in {"late_completion", "late_completed", "late"}


_SCHEDULER_SKIP_REASONS = frozenset({
    "translation_backlog",
    "circuit_open",
    "translation_timeout",
    "skipped",
})


def _is_scheduler_skip_label(label: str | None) -> bool:
    if not label:
        return False
    lowered = str(label).strip().lower()
    return lowered in _SCHEDULER_SKIP_REASONS or "backlog" in lowered


class PipelineTelemetry:
    """Unified end-to-end latency breakdown and inference waste telemetry."""

    def __init__(self, stages: tuple[str, ...] = PIPELINE_STAGE_METRICS, *, maxlen: int | None = None):
        self.latency = LatencyBreakdown(stages=stages, maxlen=maxlen)
        self.waste = InferenceWasteStats()
        self._seen_segments: set[Any] = set()

    def _register_segment(self, segment_id: Any) -> None:
        if segment_id is None:
            self.waste.segments += 1
            return
        if segment_id not in self._seen_segments:
            self._seen_segments.add(segment_id)
            self.waste.segments += 1

    def record_trace(self, trace: Any) -> None:
        self.latency.add_trace(trace)

    def record_metrics(self, metrics: Mapping[str, Any]) -> None:
        self.latency.add(metrics)

    def record_subtitle_event(self, event: Mapping[str, Any]) -> None:
        """Record full pipeline stage breakdown from a final subtitle JSON event."""
        if not isinstance(event, Mapping):
            return
        if event.get("state") not in (None, "final"):
            return
        trace = event.get("latency_trace")
        if isinstance(trace, Mapping):
            self.latency.add(trace)
        else:
            self.latency.add(event)

    @classmethod
    def from_subtitle_events(
        cls,
        events: Any,
        *,
        stages: tuple[str, ...] = PIPELINE_STAGE_METRICS,
    ) -> "PipelineTelemetry":
        telemetry = cls(stages=stages)
        for event in events:
            telemetry.record_subtitle_event(event)
        return telemetry

    def record_task(self, task: Any, *, timeout_seconds: float | None = None) -> None:
        if task is None:
            return
        trace = getattr(task, "latency_trace", None)
        if trace is not None:
            self.record_trace(trace)

        segment_id = getattr(task, "segment_id", None)
        self._register_segment(segment_id)

        raw_attempts = int(getattr(task, "_translation_attempts", 0) or 0)
        retry_count = int(getattr(task, "translation_retry_count", 0) or 0)
        attempts = raw_attempts
        if attempts <= 0:
            if retry_count > 0:
                attempts = retry_count + 1
            elif getattr(task, "llm_latency_ms", None) is not None or getattr(task, "translation", None):
                attempts = 1

        retries = max(retry_count, max(0, attempts - 1))
        self.waste.total_attempts += attempts
        self.waste.retry_count += retries

        error = getattr(task, "translation_error", None)
        is_scheduler_skip = bool(getattr(task, "_skipped", False)) or (
            attempts == 0 and _is_scheduler_skip_label(error)
        )
        is_backlog = _is_backlog_label(error)
        is_timeout = (
            bool(getattr(task, "_translation_expired", False))
            or bool(getattr(task, "_request_timed_out", False))
            or bool(getattr(task, "_deadline_short", False))
            or _is_timeout_label(error)
        )
        completed_at = getattr(task, "_completed_at", None)
        queued_at = getattr(task, "_queued_monotonic", None)
        is_late = (
            bool(getattr(task, "_late_completion", False))
            or _is_late_completion_label(error)
            or (bool(getattr(task, "_translation_expired", False)) and completed_at is not None)
            or (
                timeout_seconds is not None
                and _is_finite_number(completed_at)
                and _is_finite_number(queued_at)
                and float(completed_at) > float(queued_at) + float(timeout_seconds)
            )
        )

        validation = [
            str(item)
            for item in (getattr(task, "_attempt_validation", ()) or ())
            if not _is_scheduler_skip_label(str(item))
        ]
        # Exclude scheduler skips (_skip sets translation_validation_rejected=True).
        is_validation_reject = (
            not is_scheduler_skip
            and (bool(getattr(task, "translation_validation_rejected", False)) or bool(validation))
        )
        raw_output = getattr(task, "_attempt_raw_output", None)
        is_empty_output = (
            "empty_output" in validation
            or str(error or "").strip().lower() == "empty_output"
            or (
                attempts > 0
                and not is_timeout
                and not is_backlog
                and not is_scheduler_skip
                and (
                    (isinstance(raw_output, str) and raw_output.strip() == "")
                    or (isinstance(getattr(task, "translation", None), str) and task.translation == "" and not error)
                )
            )
        )

        if is_scheduler_skip:
            self.waste.skip_count += 1
        if is_backlog:
            self.waste.backlog_skip_count += 1
        if is_timeout:
            self.waste.timeout_count += 1
        if is_late:
            self.waste.late_completion_count += 1
        if is_validation_reject:
            self.waste.validation_reject_count += 1
        if is_empty_output:
            self.waste.empty_output_count += 1

    def record_request_log_entry(self, record: Mapping[str, Any]) -> None:
        if not isinstance(record, Mapping):
            return
        record_type = record.get("type")
        if record_type == "gpu_snapshot":
            return

        normalized_metrics: dict[str, Any] = dict(record)
        if "translation_queue_ms" not in normalized_metrics and _is_finite_number(record.get("queue_ms")):
            normalized_metrics["translation_queue_ms"] = float(record["queue_ms"])
        if "translation_inference_ms" not in normalized_metrics and _is_finite_number(record.get("attempt_ms")):
            normalized_metrics["translation_inference_ms"] = float(record["attempt_ms"])
        self.latency.add(normalized_metrics)

        segment_id = record.get("segment_id")
        self._register_segment(segment_id)

        status = record.get("status")
        status_lower = str(status or "").strip().lower()
        error = record.get("error")
        validation = record.get("validation")
        validation_list = [str(item) for item in validation] if isinstance(validation, list) else []

        # Production log_skip writes {"segment_id": ..., "status": "skipped"|"timeout", "queue_ms": ...}
        # with no attempt / attempt_ms fields. Never count skips as LLM attempts.
        is_skip_record = record_type == "skip" or (
            "attempt" not in record
            and "attempt_ms" not in record
            and (
                status_lower in {"skipped", "circuit_open"}
                or _is_backlog_label(status)
                or _is_timeout_label(status)
            )
        )

        if is_skip_record:
            self.waste.skip_count += 1
        else:
            self.waste.total_attempts += 1
            attempt_no = record.get("attempt")
            if isinstance(attempt_no, int) and not isinstance(attempt_no, bool) and attempt_no > 1:
                self.waste.retry_count += 1

        is_backlog = _is_backlog_label(status) or _is_backlog_label(error)
        is_timeout = _is_timeout_label(status) or _is_timeout_label(error)
        # Only count explicitly flagged late completions; never misclassify normal retry attempts.
        is_late = (
            bool(record.get("late_completion"))
            or _is_late_completion_label(status)
            or _is_late_completion_label(error)
        )
        is_validation_reject = (
            not is_skip_record
            and (bool(validation_list) or str(error or "").strip().lower() == "validation_rejected")
        )
        is_empty_output = (
            "empty_output" in validation_list
            or str(error or "").strip().lower() == "empty_output"
            or status_lower == "empty_output"
        )

        if is_backlog:
            self.waste.backlog_skip_count += 1
        if is_timeout:
            self.waste.timeout_count += 1
        if is_late:
            self.waste.late_completion_count += 1
        if is_validation_reject:
            self.waste.validation_reject_count += 1
        if is_empty_output:
            self.waste.empty_output_count += 1

    def ingest_jsonl(self, path: str | Path) -> int:
        file_path = Path(path)
        if not file_path.is_file():
            return 0
        loaded = 0
        with file_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    payload = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(payload, Mapping):
                    self.record_request_log_entry(payload)
                    loaded += 1
        return loaded

    @classmethod
    def from_request_log(
        cls,
        path: str | Path,
        *,
        skip_log_path: str | Path | None = None,
        stages: tuple[str, ...] = PIPELINE_STAGE_METRICS,
    ) -> "PipelineTelemetry":
        telemetry = cls(stages=stages)
        request_path = Path(path)
        telemetry.ingest_jsonl(request_path)
        resolved_skip_path = (
            Path(skip_log_path)
            if skip_log_path is not None
            else request_path.parent / "translation_skips.jsonl"
        )
        if resolved_skip_path != request_path and resolved_skip_path.is_file():
            telemetry.ingest_jsonl(resolved_skip_path)
        return telemetry

    def to_dict(self) -> dict[str, Any]:
        latency_dict = self.latency.to_dict()
        return {
            "sample_count": latency_dict["sample_count"],
            "stages": latency_dict["stages"],
            "inference_waste": self.waste.to_dict(),
        }

    def format_report(self) -> str:
        return f"{self.latency.format_report()}\n\n{self.waste.format_report()}"


def load_request_log_telemetry(
    path: str | Path,
    *,
    skip_log_path: str | Path | None = None,
) -> PipelineTelemetry:
    """Offline helper to aggregate latency and waste telemetry from translation_requests.jsonl."""
    return PipelineTelemetry.from_request_log(path, skip_log_path=skip_log_path)
