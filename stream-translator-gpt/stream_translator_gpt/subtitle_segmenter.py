from __future__ import annotations

import queue
import re
import sys
import time
import unicodedata
from collections import defaultdict
from dataclasses import dataclass

from .asr_postprocessor import asr_drops
from .common import LoopWorkerBase, TranslationTask, sec2str
from .ja_boundary import decide_japanese_boundary, is_japanese_incomplete_clause


_SENTENCE_END_RE = re.compile(r"[。！？!?…．.][」』”’）)\]]?$")
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_JAPANESE_RE = re.compile(r'[\u3040-\u30ff]')
_DEPENDENT_JAPANESE_TAIL_RE = re.compile(r'(なんて|だって|って|[がをにへ])$')


OVERLAP_DEDUP_WINDOW_SECONDS = 1.5
NO_PUNCTUATION_MODEL_IDS = frozenset()
_CONTINUATION_RE = re.compile(r"(なんて|だって|って|けど|から|ので|のに|たり|ながら|[てでしがをにへ])$")
_FILLER_RE = re.compile(
    r"(?:アハハ+|ハハハ+|フフフ+|ククク+|クハハ+|エヘヘ+|ウフフ+|ヘヘヘ+|"
    r"あはは+|ははは+|ふふふ+|くくく+|くはは+|えへへ+|うふふ+|へへへ+|あっはっは+|ふっふっふ+|"
    r"アッハッハ+|ははっ|ふふっ|ハハッ|フフッ|はぁ+|ふぅ+|ふー+|はー+|あー+|えー+|うー+|んー+)[っッー〜~]*"
)


def model_emits_punctuation(model_id: str | None) -> bool:
    return str(model_id or "").strip() not in NO_PUNCTUATION_MODEL_IDS


def is_japanese_filler_hallucination(text: str, duration_s: float) -> bool:
    if duration_s > 2.2:
        return False
    normalized = unicodedata.normalize("NFKC", text)
    number = re.sub(r"^[。！？!?…．.,、\s]+|[。！？!?…．.,、\s]+$", "", normalized)
    if re.fullmatch(r"\d{1,2}(?:\s+[a-zA-Z])?", number):
        return True
    laughter = re.sub(r"[、。！？!?…．.,，・「」『』（）()\s]", "", normalized)
    position = 0
    while match := _FILLER_RE.match(laughter, position):
        position = match.end()
    return position == len(laughter)


def is_punctuation_only(text: str) -> bool:
    text = str(text or "").strip()
    return bool(text) and all(unicodedata.category(char)[0] in {"P", "Z"} for char in text)


def remove_text_overlap(previous: str, current: str, minimum_chars: int = 4) -> str:
    previous = str(previous or "").strip()
    current = str(current or "").strip()
    if not previous or not current:
        return current

    maximum = min(len(previous), len(current), 80)
    for size in range(maximum, minimum_chars - 1, -1):
        if previous[-size:].casefold() != current[:size].casefold():
            continue
        overlap = current[:size]
        if _CJK_RE.search(overlap) or size >= 8:
            return current[size:].lstrip()
    return current


def _join_text(left: str, right: str) -> str:
    left = str(left or "").rstrip()
    right = str(right or "").lstrip()
    if not left:
        return right
    if not right:
        return left
    if _CJK_RE.search(left[-1]) or _CJK_RE.search(right[0]):
        return left + right
    separator = " " if left[-1].isalnum() and right[0].isalnum() else ""
    return left + separator + right


@dataclass
class _EmitStats:
    count: int = 0
    total_wait_ms: float = 0.0
    max_wait_ms: float = 0.0
    successful_merges: int = 0


_CONTINUATION_BOUNDARIES = ('max_length', 'adaptive_pause')


class SubtitleSegmenter(LoopWorkerBase):
    activity = None
    assembler_skip_idle_wait = True
    min_next_audio_ms = 450

    def __init__(
        self,
        deduplicate_overlap: bool = True,
        assembler_enabled: bool = True,
        assembler_wait_ms: int = 400,
        assembler_max_duration: float = 6.0,
        assembler_gap_threshold: float = 0.8,
        print_result: bool = False,
        output_timestamps: bool = False,
        *,
        emits_punctuation: bool = True,
        filler_guard_enabled: bool = False,
        punctuator: object | None = None,
        activity=None,
        assembler_skip_idle_wait: bool = True,
        min_next_audio_ms: float = 450,
        on_provisional_candidate=None,
        on_segment_finalized=None,
        on_segment_cancelled=None,
    ):
        self.on_provisional_candidate = on_provisional_candidate
        self.on_segment_finalized = on_segment_finalized
        self.on_segment_cancelled = on_segment_cancelled
        self._provisional_seq = 0
        self.activity = activity
        self.assembler_skip_idle_wait = assembler_skip_idle_wait
        self.min_next_audio_ms = min_next_audio_ms
        self._emit_count = 0
        self._emit_stats: defaultdict[str, _EmitStats] = defaultdict(_EmitStats)
        self.emits_punctuation = emits_punctuation
        self.filler_guard_enabled = filler_guard_enabled
        self.punctuator = punctuator
        self.deduplicate_overlap = bool(deduplicate_overlap)
        self.assembler_enabled = bool(assembler_enabled)
        self.assembler_wait_seconds = max(0.0, int(assembler_wait_ms)) / 1000
        self.assembler_max_duration = max(0.1, float(assembler_max_duration))
        self.assembler_gap_threshold = max(0.0, float(assembler_gap_threshold))
        self.previous_transcript = ""
        self.previous_time_range: tuple[float, float] | None = None
        self.print_result = bool(print_result)
        self.output_timestamps = bool(output_timestamps)
        print(f'[Assembler] policy=bounded-v2 enabled={self.assembler_enabled} '
              f'wait_ms={self.assembler_wait_seconds * 1000:g} '
              f'max_span_s={self.assembler_max_duration:g} gap_s={self.assembler_gap_threshold:g}', file=sys.stderr, flush=True)

    @staticmethod
    def _is_complete(task: TranslationTask) -> bool:
        text = str(task.transcript or "").strip()
        if getattr(task, 'audio_boundary', None) in _CONTINUATION_BOUNDARIES:
            return False
        tail = re.sub(r'[。！？!?…．.」』”’）)\]]+$', '', text)
        if _JAPANESE_RE.search(tail) and _DEPENDENT_JAPANESE_TAIL_RE.search(tail):
            return False
        return bool(_SENTENCE_END_RE.search(text))

    def _is_task_complete(self, task: TranslationTask) -> bool:
        return not is_japanese_incomplete_clause(task.transcript) and self._complete_without_pair(task)

    def _complete_without_pair(self, task: TranslationTask) -> bool:
        # Waiting for a possible MERGE should not force one on DEFAULT.
        if self.emits_punctuation:
            return self._is_complete(task)
        tail = re.sub(r'[。！？!?…．.」』”’）)\]]+$', '', str(task.transcript or '').strip())
        return getattr(task, 'audio_boundary', None) not in _CONTINUATION_BOUNDARIES and not _CONTINUATION_RE.search(tail)

    def _cancel_segment(self, segment_id: int | None) -> None:
        if self.on_segment_cancelled is not None and segment_id is not None:
            try:
                self.on_segment_cancelled(segment_id)
            except Exception:
                pass

    def _prepare(self, task: TranslationTask) -> TranslationTask | None:
        if task.reset_context:
            self.previous_transcript = ""
            self.previous_time_range = None
        if task.latency_trace.assembler_received_at is None:
            task.latency_trace.assembler_received_at = time.perf_counter()
        transcript = str(task.transcript or "").strip()
        if not transcript or is_punctuation_only(transcript):
            asr_drops.record("punctuation" if transcript else "empty_segment")
            self._cancel_segment(task.segment_id)
            return None
        original_transcript = transcript
        if (self.deduplicate_overlap and self.previous_time_range is not None
                and getattr(task, "audio_overlap_ms", 0) > 0):
            previous_start, previous_end = self.previous_time_range
            gap = max(0.0, task.time_range[0] - previous_end)
            if (task.time_range[0] >= previous_start
                    and gap <= OVERLAP_DEDUP_WINDOW_SECONDS):
                transcript = remove_text_overlap(self.previous_transcript, transcript)
        # Compare only with the immediately preceding ASR segment, even if it
        # was a full boundary re-emission and will not be emitted again.
        self.previous_transcript = original_transcript
        self.previous_time_range = tuple(task.time_range)
        if not transcript or is_punctuation_only(transcript):
            asr_drops.record("overlap")
            self._cancel_segment(task.segment_id)
            return None
        if self.filler_guard_enabled:
            duration_s = max(0.0, float(task.time_range[1]) - float(task.time_range[0]))
            if is_japanese_filler_hallucination(transcript, duration_s):
                asr_drops.record("filler")
                self._cancel_segment(task.segment_id)
                return None
        task.transcript = transcript
        print(f'[Assembler] received trace={task.latency_trace.trace_id} '
              f'at={task.latency_trace.assembler_received_at:.6f} '
              f'range={task.time_range[0]:.3f}:{task.time_range[1]:.3f} '
              f'boundary={getattr(task, "audio_boundary", None)} '
              f'complete={self._is_task_complete(task)}', file=sys.stderr, flush=True)
        return task

    def _merge(self, first: TranslationTask, second: TranslationTask) -> TranslationTask:
        left = first.transcript
        tail = re.sub(r'[。！？!?…．.」』”’）)\]]+$', '', str(left or '').strip())
        if left.endswith('。') and is_japanese_incomplete_clause(left):
            left = tail
        elif self.emits_punctuation and _JAPANESE_RE.search(tail) and _DEPENDENT_JAPANESE_TAIL_RE.search(tail):
            left = tail
        if (not self.emits_punctuation and self.punctuator is None
                and getattr(first, 'audio_boundary', None) not in _CONTINUATION_BOUNDARIES):
            left = left.rstrip()
            seam = left[-1:] + second.transcript.lstrip()[:1]
            if re.fullmatch(r"[\u3040-\u30ff\u3400-\u9fff]{2}", seam) and seam.isalpha():
                left += "、"
        first.transcript = _join_text(left, second.transcript)
        first.raw_transcript = _join_text(first.raw_transcript, second.raw_transcript)
        first.time_range = (first.time_range[0], second.time_range[1])
        if first.asr_latency_ms is not None and second.asr_latency_ms is not None:
            first.asr_latency_ms += second.asr_latency_ms
        received_at = first.latency_trace.assembler_received_at
        first.latency_trace.merge(second.latency_trace)
        # The deadline belongs to the first fragment, including after a merge.
        first.latency_trace.assembler_received_at = received_at
        first.audio_boundary = getattr(second, 'audio_boundary', None)
        if second.segment_id != first.segment_id:
            self._cancel_segment(second.segment_id)
        return first

    def _can_merge(self, first: TranslationTask, second: TranslationTask) -> bool:
        duration = second.time_range[1] - first.time_range[0]
        gap = max(0.0, second.time_range[0] - first.time_range[1])
        if second.reset_context or not (
            duration <= self.assembler_max_duration and gap <= self.assembler_gap_threshold
        ):
            return False
        ja_decision = decide_japanese_boundary(
            first.transcript, second.transcript, gap_ms=round(gap * 1000.0, 6),
            audio_boundary=getattr(first, 'audio_boundary', None),
        )
        if ja_decision.decision == 'SPLIT':
            return False
        if ja_decision.decision == 'MERGE':
            return True
        return not self._complete_without_pair(first)

    def _emit(self, task: TranslationTask, output_queue: queue.SimpleQueue[TranslationTask], reason: str = 'complete') -> None:
        if self.on_segment_finalized is not None and task.segment_id is not None:
            try:
                self.on_segment_finalized(task.segment_id)
            except Exception:
                pass
        punct_log = ""
        if self.punctuator is not None:
            punct_started_at = time.perf_counter()
            task.transcript = self.punctuator.restore(task.transcript)
            punct_ms = (time.perf_counter() - punct_started_at) * 1000
            punct_log = f" punct_ms={punct_ms:.1f}"
        task.latency_trace.assembler_emitted_at = time.perf_counter()
        waited = (task.latency_trace.assembler_emitted_at - task.latency_trace.assembler_received_at) * 1000
        merged_count = len(task.latency_trace.merged_trace_ids)
        print(f'[Assembler] trace={task.latency_trace.trace_id} '
              f'at={task.latency_trace.assembler_emitted_at:.6f} '
              f'range={task.time_range[0]:.3f}:{task.time_range[1]:.3f} '
              f'boundary={getattr(task, "audio_boundary", None)} reason={reason} '
              f'merged={merged_count} wait_ms={waited:.1f}{punct_log}',
              file=sys.stderr, flush=True)
        if task.translation_queued_at is None:
            task.translation_queued_at = task.latency_trace.assembler_emitted_at
        task.latency_trace.translation_queued_at = task.translation_queued_at
        if self.print_result:
            import os
            if os.environ.get("STREAM_TRANSLATOR_STRUCTURED_ORIGINAL") == "1":
                from .common import emit_subtitle_event
                from .subtitle_sharing import format_srt_timestamp
                start, end = map(format_srt_timestamp, task.time_range)
                emit_subtitle_event({"timestamp": f"{start} -> {end}", "original": task.transcript,
                                     "translated": "", "segment_id": task.segment_id})
            elif self.output_timestamps:
                timestamp = f'{sec2str(task.time_range[0])} --> {sec2str(task.time_range[1])}'
                print(f'{timestamp} {task.transcript}', flush=True)
            else:
                print(task.transcript, flush=True)
        output_queue.put(task)
        stats = self._emit_stats[reason]
        stats.count += 1
        stats.total_wait_ms += waited
        stats.max_wait_ms = max(stats.max_wait_ms, waited)
        stats.successful_merges += merged_count
        self._emit_count += 1
        if self._emit_count % 300 == 0:
            self._log_wait_summary(periodic=True)

    def _log_wait_summary(self, *, periodic: bool = False):
        suffix = " (periodic)" if periodic else ""
        print(f"[INFO] {self.stats_summary()}{suffix}", file=sys.stderr, flush=True)

    def stats_summary(self) -> str:
        reasons = " ".join(
            f"{reason}(count={stats.count}, total_wait_ms={stats.total_wait_ms:.1f}, "
            f"max_wait_ms={stats.max_wait_ms:.1f}, successful_merges={stats.successful_merges})"
            for reason, stats in sorted(self._emit_stats.items())
        )
        return f"[Assembler] wait summary {reasons or 'no emits'}"

    def loop(
        self,
        input_queue: queue.SimpleQueue[TranslationTask],
        output_queue: queue.SimpleQueue[TranslationTask],
    ):
        pending = None
        try:
            while True:
                if pending is None:
                    task = input_queue.get()
                    if task is None:
                        break
                    pending = self._prepare(task)
                    if pending is None:
                        continue

                if self.on_provisional_candidate is not None:
                    if pending.segment_id is None:
                        self._provisional_seq += 1
                        pending.segment_id = self._provisional_seq
                    try:
                        self.on_provisional_candidate(pending.segment_id, pending.transcript)
                    except Exception:
                        pass

                if not self.assembler_enabled or self._is_task_complete(pending):
                    self._emit(pending, output_queue, 'complete' if self.assembler_enabled else 'disabled')
                    pending = None
                    continue

                # Future audio extends the span; at the cap there is no merge budget.
                if pending.time_range[1] - pending.time_range[0] >= self.assembler_max_duration:
                    self._emit(pending, output_queue, 'max_span')
                    pending = None
                    continue

                remaining = max(0.0, self.assembler_wait_seconds -
                                (time.perf_counter() - pending.latency_trace.assembler_received_at))
                # Check completed results last so an ASR handoff cannot hide a merge.
                if (remaining > 0 and self.assembler_skip_idle_wait and self.activity is not None
                        and self.assembler_wait_seconds * 1000 < self.min_next_audio_ms
                        and self.activity.is_idle() and input_queue.empty()):
                    self._emit(pending, output_queue, 'idle')
                    pending = None
                    continue
                wait_started = time.perf_counter()
                try:
                    task = input_queue.get(timeout=remaining)
                except queue.Empty:
                    self._emit(pending, output_queue, 'timeout')
                    pending = None
                    continue

                if task is None:
                    self._emit(pending, output_queue, 'end_of_stream')
                    break

                if task.reset_context:
                    self._emit(pending, output_queue, 'reset_context')
                    pending = self._prepare(task)
                    continue

                task = self._prepare(task)
                if task is None:
                    elapsed = time.perf_counter() - wait_started
                    if elapsed >= self.assembler_wait_seconds:
                        self._emit(pending, output_queue, 'timeout')
                        pending = None
                    continue

                if self._can_merge(pending, task):
                    pending = self._merge(pending, task)
                else:
                    reason = ('max_span' if task.time_range[1] - pending.time_range[0] > self.assembler_max_duration
                              else 'gap')
                    self._emit(pending, output_queue, reason)
                    pending = task
        finally:
            self._log_wait_summary()
            asr_drops.flush()

        output_queue.put(None)
