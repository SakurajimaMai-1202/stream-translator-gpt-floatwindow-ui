from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from math import isfinite
from threading import Lock
from typing import Literal

import numpy as np

from .common import AUDIO_STREAM_GAP, SAMPLE_RATE

RingBufferMode = Literal["low_latency", "full_capture"]
DEFAULT_LOW_LATENCY_SECONDS = 5.0
DEFAULT_FULL_CAPTURE_SECONDS = 30.0


@dataclass(frozen=True)
class RingBufferStats:
    mode: str
    max_seconds: float
    buffered_frames: int
    buffered_samples: int
    buffered_seconds: float
    dropped_frames: int
    dropped_samples: int
    dropped_seconds: float
    memory_bytes: int
    drained: bool
    cancelled: bool


class StartupAudioRingBuffer:
    """Keep the newest startup audio within a mode-specific sample budget."""

    def __init__(
        self,
        *,
        mode: RingBufferMode = "low_latency",
        max_seconds: float | None = None,
        sample_rate: int = SAMPLE_RATE,
        gap_sentinel: object = AUDIO_STREAM_GAP,
    ):
        if mode not in ("low_latency", "full_capture"):
            raise ValueError("Invalid ring buffer mode")
        if not isfinite(sample_rate) or sample_rate <= 0:
            raise ValueError("sample_rate must be positive and finite")
        if max_seconds is None:
            max_seconds = (
                DEFAULT_LOW_LATENCY_SECONDS
                if mode == "low_latency"
                else DEFAULT_FULL_CAPTURE_SECONDS
            )
        if not isfinite(max_seconds) or max_seconds <= 0:
            raise ValueError("max_seconds must be positive and finite")

        self._mode = mode
        self._max_seconds = float(max_seconds)
        self._sample_rate = sample_rate
        self._max_samples = max(1, int(round(max_seconds * sample_rate)))
        self._gap_sentinel = gap_sentinel
        self._lock = Lock()
        self._items = deque()
        self._buffered_frames = 0
        self._buffered_samples = 0
        self._dropped_frames = 0
        self._dropped_samples = 0
        self._drained = False
        self._cancelled = False

    def push(self, item: np.ndarray | object) -> bool:
        with self._lock:
            if self._cancelled or self._drained:
                return False
            if item is self._gap_sentinel:
                if not self._items or self._items[-1] is not item:
                    self._items.append(item)
                return True

            frame = np.asarray(item, dtype=np.float32).reshape(-1)
            if frame.size == 0:
                return False

            evicted = False
            while self._items and self._buffered_samples + frame.size > self._max_samples:
                oldest = self._items.popleft()
                evicted = True
                if oldest is not self._gap_sentinel:
                    self._buffered_frames -= 1
                    self._buffered_samples -= oldest.size
                    self._dropped_frames += 1
                    self._dropped_samples += oldest.size
            if evicted:
                while self._items and self._items[0] is self._gap_sentinel:
                    self._items.popleft()

            if frame.size > self._max_samples:
                self._dropped_frames += 1
                self._dropped_samples += frame.size - self._max_samples
                frame = frame[-self._max_samples:]
            self._items.append(frame.copy())
            self._buffered_frames += 1
            self._buffered_samples += frame.size
            return True

    def drain_to_queue(self, output_queue, *, put_fn=None) -> int:
        """Detach the buffer atomically, then deliver outside the lock."""
        with self._lock:
            if self._cancelled or self._drained:
                return 0
            items = self._items
            self._items = deque()
            self._buffered_frames = 0
            self._buffered_samples = 0
            self._drained = True

        put = output_queue.put if put_fn is None else put_fn
        count = 0
        while items:
            put(items.popleft())
            count += 1
        return count

    def cancel(self) -> int:
        with self._lock:
            cleared_frames = self._buffered_frames
            self._items.clear()
            self._buffered_frames = 0
            self._buffered_samples = 0
            self._cancelled = True
            return cleared_frames

    def stats(self) -> RingBufferStats:
        with self._lock:
            return RingBufferStats(
                mode=self._mode,
                max_seconds=self._max_seconds,
                buffered_frames=self._buffered_frames,
                buffered_samples=self._buffered_samples,
                buffered_seconds=self._buffered_samples / self._sample_rate,
                dropped_frames=self._dropped_frames,
                dropped_samples=self._dropped_samples,
                dropped_seconds=self._dropped_samples / self._sample_rate,
                memory_bytes=self._buffered_samples * 4,
                drained=self._drained,
                cancelled=self._cancelled,
            )
