import atexit
import json
import weakref
import os
import re
import threading
import itertools
import time
import uuid
import io
import queue
from dataclasses import dataclass, field
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import TYPE_CHECKING
from urllib.parse import urlparse

if TYPE_CHECKING:
    # Annotation only: the packaged GUI backend imports this module for test
    # translations and does not bundle numpy.
    import numpy as np

SAMPLE_RATE = 16000
SAMPLES_PER_FRAME = 512  # Requested by silero-vad >= v5
FRAME_DURATION = SAMPLES_PER_FRAME / SAMPLE_RATE
# In-band marker used between the stream reader and AudioSlicer. It is not an
# end-of-stream marker: buffered speech must be flushed, then capture continues.
AUDIO_STREAM_GAP = object()


class AudioSourceQueue(queue.SimpleQueue):
    """Keep timing metadata with a frame without changing the public item protocol.

    Ordinary consumers receive ndarray / AUDIO_STREAM_GAP / None. The slicer
    opts into get_with_timeline(); pairing inside the queue keeps queued gaps
    and frames aligned even when the producer runs ahead of the consumer.
    """

    def put(self, item, block=True, timeout=None, *, timeline_advance=0.0):
        super().put((item, timeline_advance, time.perf_counter()), block, timeout)

    def put_nowait(self, item):
        self.put(item)

    def get_with_timeline(self, block=True, timeout=None):
        item, advance, _ = self.get_with_arrival(block, timeout)
        return item, advance

    def get_with_arrival(self, block=True, timeout=None):
        return super().get(block, timeout)

    def get(self, block=True, timeout=None):
        item, _ = self.get_with_timeline(block, timeout)
        return item

    def get_nowait(self):
        return self.get(block=False)

RED = '\033[91m'
YELLOW = '\033[93m'
GREEN = "\033[32m"
BOLD = '\033[1m'
ENDC = '\033[0m'

INFO = f'{GREEN}[INFO]{ENDC} '
WARNING = f'{YELLOW}[WARNING]{ENDC} '
ERROR = f'{RED}[ERROR]{ENDC} '


_stdio_lock = threading.RLock()
_event_stdout = None


class _LineAtomicStream:
    """Keep print's separate text and newline writes together across threads."""

    def __init__(self, stream):
        self._stream = stream
        self._lock = threading.RLock()
        self._pending = {}
        atexit.register(self._drain)

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._stream, name)

    def _take_pending(self):
        owner, text = self._pending.pop(threading.get_ident(), (None, ""))
        if owner is not None and owner() is not threading.current_thread():
            # The OS recycled a departed writer's thread ID.
            self._stream.write(text + "\n")
            return ""
        return text

    def write(self, text):
        with self._lock:
            if self._stream.closed:
                raise ValueError("I/O operation on closed file")
            thread = threading.get_ident()
            combined = self._take_pending() + text
            end = combined.rfind("\n") + 1
            if len(combined) - end > 64 * 1024:
                end = len(combined)
            if end:
                self._stream.write(combined[:end])
            if end < len(combined):
                self._pending[thread] = (weakref.ref(threading.current_thread()), combined[end:])
            return len(text)

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def flush(self):
        import sys
        # At shutdown a daemon writer may hold the lock while blocked on a full
        # pipe; the interpreter's final flush must not wait for it forever.
        if not self._lock.acquire(timeout=0.2 if sys.is_finalizing() else -1):
            return
        try:
            pending = self._take_pending()
            if pending:
                self._stream.write(pending)
            self._stream.flush()
        finally:
            self._lock.release()

    def _drain(self):
        # A daemon writer may be blocked on a full pipe at interpreter exit.
        if not self._lock.acquire(timeout=0.2):
            return
        try:
            pending = [text for _, text in self._pending.values()]
            self._pending.clear()
            if pending and not self._stream.closed:
                self._stream.write("".join(text if text.endswith("\n") else text + "\n"
                                           for text in pending))
                self._stream.flush()
        finally:
            self._lock.release()

    def close(self):
        with self._lock:
            try:
                self._drain()
            finally:
                atexit.unregister(self._drain)
                self._stream.close()

    def __enter__(self):
        if self._stream.closed:
            raise ValueError("I/O operation on closed file")
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()


SUBTITLE_EVENT_PREFIX = "__ST_SUBTITLE_EVENT__"


def emit_subtitle_event(data):
    # Allocate under the write lock so concurrent outputs stay in sequence.
    with _stdio_lock:
        out = event_stdout()
        if out is None:
            return
        seq = getattr(emit_subtitle_event, "_seq", 0) + 1
        data["event_seq"] = seq
        line = SUBTITLE_EVENT_PREFIX + json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        out.write(line + "\n")
        out.flush()
        emit_subtitle_event._seq = seq


def event_stdout():
    import sys
    return _event_stdout if _event_stdout is not None else sys.stdout


def configure_utf8_stdio() -> None:
    global _event_stdout
    import sys
    with _stdio_lock:
        _configure_windows_stdio()
        for name in ("stdout", "stderr"):
            stream = getattr(sys, name)
            if stream is not None and not isinstance(stream, _LineAtomicStream):
                setattr(sys, name, _LineAtomicStream(stream))
        # Keep the first wrapper: a later call made inside redirect_stdout would
        # otherwise point subtitle events at a throwaway StringIO for good.
        if _event_stdout is None and isinstance(sys.stdout, _LineAtomicStream):
            _event_stdout = sys.stdout


def _configure_windows_stdio() -> None:
    """Keep Windows worker-thread output from crashing on non-CP950 text."""
    if os.name != "nt":
        return
    os.environ["PYTHONIOENCODING"] = "utf-8"
    os.environ["PYTHONUTF8"] = "1"
    os.environ["PYTHONUNBUFFERED"] = "1"
    import sys
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name)
        if isinstance(stream, _LineAtomicStream):
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
            continue
        except (AttributeError, OSError, ValueError):
            pass
        buffer = getattr(stream, "buffer", None)
        if buffer is not None:
            try:
                setattr(
                    sys,
                    stream_name,
                    io.TextIOWrapper(buffer, encoding="utf-8", errors="replace", line_buffering=True),
                )
            except (OSError, ValueError):
                pass


def _elapsed_ms(start: float | None, end: float | None) -> float | None:
    if start is None or end is None or end < start:
        return None
    return (end - start) * 1000


@dataclass
class LatencyTrace:
    """Monotonic timestamps carried with one subtitle through the pipeline."""

    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    merged_trace_ids: list[str] = field(default_factory=list)
    audio_duration_ms: float | None = None
    capture_started_at: float | None = None
    first_speech_at: float | None = None
    last_speech_at: float | None = None
    slice_emitted_at: float | None = None
    asr_queued_at: float | None = None
    asr_started_at: float | None = None
    asr_finished_at: float | None = None
    asr_queue_accumulated_ms: float | None = None
    asr_inference_accumulated_ms: float | None = None
    assembler_received_at: float | None = None
    assembler_emitted_at: float | None = None
    translation_queued_at: float | None = None
    translation_started_at: float | None = None
    translation_finished_at: float | None = None
    subtitle_delivered_at: float | None = None
    asr_queue_audio_seconds: float | None = None
    asr_queue_oldest_wait_ms: float | None = None
    asr_queue_depth: int | None = None

    asr_decode_ms: float | None = None

    def merge(self, other: "LatencyTrace") -> None:
        self.merged_trace_ids.extend([other.trace_id, *other.merged_trace_ids])
        if other.audio_duration_ms is not None:
            self.audio_duration_ms = (self.audio_duration_ms or 0.0) + other.audio_duration_ms
        for accumulator in ("asr_queue_accumulated_ms", "asr_inference_accumulated_ms", "asr_decode_ms"):
            incoming = getattr(other, accumulator)
            if incoming is not None:
                setattr(self, accumulator, (getattr(self, accumulator) or 0.0) + incoming)
        for name in ("first_speech_at", "capture_started_at", "asr_queued_at", "asr_started_at"):
            current = getattr(self, name)
            incoming = getattr(other, name)
            if incoming is not None and (current is None or incoming < current):
                setattr(self, name, incoming)
        for name in ("last_speech_at", "slice_emitted_at", "asr_finished_at", "assembler_received_at"):
            current = getattr(self, name)
            incoming = getattr(other, name)
            if incoming is not None and (current is None or incoming > current):
                setattr(self, name, incoming)

    def metrics(self) -> dict[str, float | str | list[str] | None]:
        audio_duration_ms = self.audio_duration_ms
        asr_inference_ms = self.asr_inference_accumulated_ms
        if asr_inference_ms is None:
            asr_inference_ms = _elapsed_ms(self.asr_started_at, self.asr_finished_at)
        asr_queue_ms = self.asr_queue_accumulated_ms
        if asr_queue_ms is None:
            asr_queue_ms = _elapsed_ms(self.asr_queued_at, self.asr_started_at)
        metrics = {
            "trace_id": self.trace_id,
            "merged_trace_ids": list(self.merged_trace_ids),
            "capture_wait_ms": _elapsed_ms(self.capture_started_at, self.slice_emitted_at),
            "speech_to_slice_ms": _elapsed_ms(self.last_speech_at, self.slice_emitted_at),
            "audio_duration_ms": audio_duration_ms,
            "asr_queue_ms": asr_queue_ms,
            "asr_inference_ms": asr_inference_ms,
            "asr_realtime_factor": (
                asr_inference_ms / audio_duration_ms
                if asr_inference_ms is not None and audio_duration_ms and audio_duration_ms > 0
                else None
            ),
            "assembler_wait_ms": _elapsed_ms(self.assembler_received_at, self.assembler_emitted_at),
            "translation_queue_ms": _elapsed_ms(self.translation_queued_at, self.translation_started_at),
            "translation_inference_ms": _elapsed_ms(self.translation_started_at, self.translation_finished_at),
            "retirement_wait_ms": _elapsed_ms(self.translation_finished_at, getattr(self, "translation_retired_at", None)),
            "exporter_queue_ms": _elapsed_ms(getattr(self, "translation_retired_at", None), self.subtitle_delivered_at),
            "delivery_ms": _elapsed_ms(self.translation_finished_at, self.subtitle_delivered_at),
            "end_to_end_ms": _elapsed_ms(self.last_speech_at, self.subtitle_delivered_at),
            "first_speech_to_delivery_ms": _elapsed_ms(self.first_speech_at, self.subtitle_delivered_at),
            "speech_end_to_final_delivery_ms": _elapsed_ms(self.last_speech_at, self.subtitle_delivered_at),
            "asr_queue_audio_seconds": self.asr_queue_audio_seconds,
            "asr_queue_oldest_wait_ms": self.asr_queue_oldest_wait_ms,
            "asr_queue_depth": self.asr_queue_depth,
        }
        if self.asr_decode_ms is not None:
            metrics["asr_decode_ms"] = self.asr_decode_ms
        return metrics


class TranslationTask:
    _segment_counter = itertools.count(1)
    _segment_counter_lock = threading.Lock()

    @classmethod
    def reserve_segment_id(cls) -> int:
        with cls._segment_counter_lock:
            return next(cls._segment_counter)

    def __init__(self, audio: 'np.ndarray', time_range: tuple[float, float], latency_trace: LatencyTrace | None = None,
                 speech_rms: float | None = None, segment_id: int | None = None):
        self.segment_id = segment_id if segment_id is not None else self.reserve_segment_id()
        self.audio = audio
        self.speech_rms = speech_rms
        self.reset_context = False
        self.latency_trace = latency_trace or LatencyTrace()
        self.raw_transcript = None
        self.transcript = None
        self.translation = None
        self.time_range = time_range
        self.start_time = None
        self.translation_failed = False
        self.translation_kana_fallback = False
        self.translation_validation_rejected = False
        self.asr_latency_ms = None
        self.llm_latency_ms = None
        self._llm_latency_started_at = None
        self._llm_first_started_at = None
        self.translation_retry_ms = None
        self.translation_retry_count = 0
        self.created_at_monotonic = time.perf_counter()
        self.translation_queued_at = None
        self.translation_queue_latency_ms = None
        self.total_latency_ms = None
        self.translation_provider = None
        self.translation_model = None
        self.translation_error = None
        self.translation_result = None
        self.translation_prompt_tokens = None
        self.translation_completion_tokens = None
        self._translation_attempts = 0
        self._translation_inflight = False


@dataclass(frozen=True)
class PartialASRJob:
    """Single-slot, display-only early partial ASR snapshot."""

    segment_id: int
    generation: int
    audio: 'np.ndarray'
    speech_samples: int
    submitted_at: float


class LatestPartialSlot:
    """Thread-safe capacity=1 side channel isolated from ObservableTaskQueue."""

    MODE_PERIODIC = "periodic"
    MODE_ONESHOT = "oneshot"
    MODE_PAUSED = "paused"

    def __init__(
        self,
        max_invalidated: int = 512,
        *,
        slow_ms: float = 250.0,
        pause_ms: float = 500.0,
        hard_pause_ms: float = 1000.0,
        consecutive_limit: int = 2,
    ):
        self._lock = threading.Lock()
        self._job: PartialASRJob | None = None
        self._generation = 0
        self._invalidated: dict[int, None] = {}
        self._max_invalidated = max(32, int(max_invalidated))
        self._slow_ms = float(slow_ms)
        self._pause_ms = float(pause_ms)
        self._hard_pause_ms = float(hard_pause_ms)
        self._consecutive_limit = max(1, int(consecutive_limit))
        self._mode = self.MODE_PERIODIC
        self._slow_streak = 0
        self._pause_streak = 0

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def mode(self) -> str:
        with self._lock:
            return self._mode

    def record_decode_ms(self, elapsed_ms: float) -> str | None:
        """Record one partial decode duration and degrade mode if CPU is too slow.

        Returns the new mode string only when a downgrade transition occurs.
        """
        ms = float(elapsed_ms)
        with self._lock:
            if self._mode == self.MODE_PAUSED:
                return None
            if ms >= self._hard_pause_ms:
                self._mode = self.MODE_PAUSED
                self._job = None
                return self._mode
            if ms >= self._pause_ms:
                self._pause_streak += 1
                self._slow_streak += 1
                if self._pause_streak >= self._consecutive_limit:
                    self._mode = self.MODE_PAUSED
                    self._job = None
                    return self._mode
                if self._mode == self.MODE_PERIODIC and self._slow_streak >= self._consecutive_limit:
                    self._mode = self.MODE_ONESHOT
                    return self._mode
                return None
            if ms >= self._slow_ms:
                self._pause_streak = 0
                self._slow_streak += 1
                if self._mode == self.MODE_PERIODIC and self._slow_streak >= self._consecutive_limit:
                    self._mode = self.MODE_ONESHOT
                    return self._mode
                return None
            self._slow_streak = 0
            self._pause_streak = 0
            return None

    def offer(self, job: PartialASRJob) -> bool:
        with self._lock:
            if (self._mode == self.MODE_PAUSED
                    or job.generation != self._generation
                    or job.segment_id in self._invalidated):
                return False
            self._job = job
            return True

    def take_latest(self) -> PartialASRJob | None:
        with self._lock:
            job = self._job
            self._job = None
            if job is None:
                return None
            if job.generation != self._generation or job.segment_id in self._invalidated:
                return None
            return job

    def is_fresh(self, segment_id: int, generation: int) -> bool:
        with self._lock:
            return generation == self._generation and segment_id not in self._invalidated

    def invalidate(self, segment_id: int | None) -> None:
        if segment_id is None:
            return
        with self._lock:
            if self._job is not None and self._job.segment_id == segment_id:
                self._job = None
            self._invalidated[segment_id] = None
            if len(self._invalidated) > self._max_invalidated:
                oldest = next(iter(self._invalidated))
                del self._invalidated[oldest]

    def clear(self) -> int:
        with self._lock:
            self._job = None
            self._generation += 1
            self._invalidated.clear()
            return self._generation


class ObservableTaskQueue(queue.Queue):
    """Task queue exposing numeric backlog only, never audio or transcript content."""

    def __init__(self, maxsize=0, *, audio_source=None):
        super().__init__(maxsize)
        self._audio_source = audio_source
        self._speech_pending = False
        self._in_flight = False

    def set_speech_pending(self, pending):
        with self.mutex:
            self._speech_pending = pending

    def _get(self):
        # Queue.get holds the mutex across dequeue and the single worker handoff.
        task = super()._get()
        self._in_flight = task is not None
        return task

    def finish_asr(self, results=None, task=None):
        with self.mutex:
            if results is not None:
                results.put(task)  # unbounded SimpleQueue
            self._in_flight = False

    def is_idle(self):
        with self.mutex:
            return not (self._speech_pending or self.queue or self._in_flight
                        or (self._audio_source is not None and not self._audio_source.empty()))

    def snapshot(self) -> dict[str, float | int]:
        now = time.perf_counter()
        with self.mutex:
            tasks = [item for item in self.queue if isinstance(item, TranslationTask)]
        audio_seconds = 0.0
        oldest_wait = 0.0
        for task in tasks:
            try:
                audio_seconds += len(task.audio) / SAMPLE_RATE
            except (TypeError, AttributeError):
                pass
            oldest_wait = max(oldest_wait, now - task.created_at_monotonic)
        return {
            "depth": len(tasks),
            "audio_seconds": audio_seconds,
            "oldest_wait_ms": max(0.0, oldest_wait) * 1000,
        }


# Item counts are approximate, diagnostic only; queues remain unbounded.
QUEUE_BACKLOG_WARNING_THRESHOLD = 1000
QUEUE_BACKLOG_RECOVERY_THRESHOLD = 500


class QueueBacklogMonitor:
    """Warn once until backlog drains below the hysteresis recovery level."""

    def __init__(self, pending, stage):
        self.pending = pending
        self.stage = stage
        self._warned = False
        self._lock = threading.Lock()

    def check(self):
        # qsize is O(1) on the worker queues; never inspect or copy audio.
        with self._lock:
            try:
                depth = self.pending.qsize()
            except (AttributeError, NotImplementedError):
                return
            if self._warned:
                if depth <= QUEUE_BACKLOG_RECOVERY_THRESHOLD:
                    self._warned = False
            elif depth > QUEUE_BACKLOG_WARNING_THRESHOLD:
                self._warned = True
                # Plain diagnostic prefix is the desktop's warning/status channel.
                print(f'[WARNING] Queue backlog at {self.stage}: approximately '
                      f'{depth} items pending', flush=True)


def create_pipeline_backlog_monitors(getter_to_slicer, slicer_to_transcriber,
                                     transcriber_to_segmenter, segmenter_to_translator,
                                     translator_to_exporter):
    """Share stage labels and queue selection across both engine entry paths."""
    translating = translator_to_exporter is not segmenter_to_translator
    monitors = [
        QueueBacklogMonitor(getter_to_slicer, 'audio getter -> slicer'),
        QueueBacklogMonitor(slicer_to_transcriber, 'slicer -> ASR'),
        QueueBacklogMonitor(transcriber_to_segmenter, 'ASR -> segmenter'),
        QueueBacklogMonitor(segmenter_to_translator,
                            'segmenter -> translation' if translating
                            else 'segmenter -> exporter'),
    ]
    if translating:
        monitors.append(QueueBacklogMonitor(translator_to_exporter,
                                           'translation -> exporter'))
    return monitors


class LoopWorkerBase(ABC):

    @abstractmethod
    def loop(self):
        pass


def start_daemon_thread(func, *args, **kwargs):
    thread = threading.Thread(target=func, args=args, kwargs=kwargs)
    thread.daemon = True
    thread.start()
    return thread


class PipelineWorkers:
    """Propagate worker failures to the pipeline owner instead of hanging."""

    def __init__(self):
        self._lock = threading.Lock()
        self._failure = None

    def start(self, func, *args, **kwargs):
        def run():
            try:
                func(*args, **kwargs)
            except BaseException as exc:
                with self._lock:
                    if self._failure is None:
                        self._failure = (func.__qualname__, exc)
        return start_daemon_thread(run)

    def raise_if_failed(self):
        with self._lock:
            failure = self._failure
        if failure is not None:
            name, exc = failure
            raise RuntimeError(f'Pipeline worker {name} failed: {exc}') from exc


def sec2str(second: float):
    dt = datetime.fromtimestamp(second, tz=timezone.utc)
    hours = int(second // 3600)
    result = f'{hours:02d}:' + dt.strftime('%M:%S')
    result += ',' + f'{int(second * 1000 % 1000):03d}'
    return result


class ApiKeyPool():

    @classmethod
    def init(cls, openai_api_key, google_api_key):
        cls.openai_api_key_list = [key.strip() for key in openai_api_key.split(',')] if openai_api_key else None
        cls.openai_api_key_index = 0
        cls.use_openai_api()
        cls.google_api_key_list = [key.strip() for key in google_api_key.split(',')] if google_api_key else None
        cls.google_api_key_index = 0
        cls.use_google_api()

    @classmethod
    def use_openai_api(cls):
        if not cls.openai_api_key_list:
            return
        os.environ['OPENAI_API_KEY'] = cls.openai_api_key_list[cls.openai_api_key_index]
        cls.openai_api_key_index = (cls.openai_api_key_index + 1) % len(cls.openai_api_key_list)

    @classmethod
    def use_google_api(cls):
        if not cls.google_api_key_list:
            return
        os.environ['GOOGLE_API_KEY'] = cls.google_api_key_list[cls.google_api_key_index]
        cls.google_api_key_index = (cls.google_api_key_index + 1) % len(cls.google_api_key_list)


def is_url(address):
    parsed_url = urlparse(address)

    if parsed_url.scheme and parsed_url.scheme != 'file':
        if parsed_url.netloc or (parsed_url.scheme in ['mailto', 'tel', 'data']):
            return True

    if parsed_url.scheme == 'file':
        return False

    if parsed_url.netloc:
        return True

    if os.name == 'nt':
        if re.match(r'^[a-zA-Z]:[\\/]', address):
            return False
        if address.startswith('\\\\') or address.startswith('//'):
            return False
        if '\\' in address and '/' not in address:
            return False

    if address.startswith('/') or address.startswith('./') or address.startswith('../'):
        return False

    if '/' in address or (os.name == 'nt' and '\\' in address):
        if not parsed_url.scheme and not parsed_url.netloc:
            return False

    return False
