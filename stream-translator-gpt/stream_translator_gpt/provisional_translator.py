"""Opt-in, display-only previews. Call start() for background processing,
or flush_sync() to drain queued translations on the calling thread.
"""
from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from typing import Literal

ProvisionalMode = Literal["off", "original_preview", "provisional_translate"]


@dataclass(frozen=True)
class ProvisionalEvent:
    session_id: str
    segment_id: int
    revision: int
    state: Literal["provisional", "cancelled"]
    original: str
    translated: str
    export_eligible: bool = field(default=False, init=False)
    context_eligible: bool = field(default=False, init=False)

    def to_payload(self) -> dict:
        return {key: getattr(self, key) for key in (
            "session_id", "segment_id", "revision", "state", "original", "translated"
        )}


@dataclass(frozen=True)
class ProvisionalStats:
    submitted: int = 0
    emitted: int = 0
    cancelled: int = 0
    skipped_busy: int = 0
    skipped_disabled: int = 0
    dropped_stale: int = 0
    replaced_pending: int = 0
    errors: int = 0


class ProvisionalTranslatorController:
    """One pending slot shared by all segments. submitted counts accepted inputs.

    Delivery is serialized with state changes. emit_fn should return promptly
    and never wait on another controller thread. translate_fn runs unlocked.
    """

    def __init__(self, *, mode: ProvisionalMode = "off", session_id: str = "session-1",
                 translate_fn=None, is_primary_busy=None, emit_fn=None, min_chars: int = 4,
                 emit_original_immediately: bool = False):
        if mode not in ("off", "original_preview", "provisional_translate"):
            raise ValueError("Unknown provisional mode: %r" % mode)
        self._mode = mode
        self._session = session_id
        self._translate = translate_fn
        self._busy = is_primary_busy
        self._emit = emit_fn
        self._min_chars = min_chars
        self._emit_original_immediately = bool(emit_original_immediately)
        self._cv = threading.Condition()
        self._counts = vars(ProvisionalStats()).copy()
        self._finalized = OrderedDict()
        self._revisions = {}
        self._last_original = {}
        self._active = set()
        self._pending_candidate = None
        self._inflight = None
        self._worker = None
        self._stopping = False

    def stats(self) -> ProvisionalStats:
        with self._cv:
            return ProvisionalStats(**self._counts)

    def _next(self, segment_id):
        revision = self._revisions.get(segment_id, 0) + 1
        self._revisions[segment_id] = revision
        return revision

    def _blocked(self):
        try:
            if self._busy is None or not self._busy():
                return False
            self._counts["skipped_busy"] += 1
        except Exception:
            self._counts["errors"] += 1
        return True

    def _deliver(self, event):
        if event.state == "provisional":
            self._active.add(event.segment_id)
            self._counts["emitted"] += 1
        else:
            self._counts["cancelled"] += 1
        if self._emit is not None:
            try:
                self._emit(event)
            except Exception:
                self._counts["errors"] += 1

    def submit_original_only(self, segment_id: int, original_text: str) -> bool:
        """Emit an immediate original-only preview without queueing any LLM translation."""
        with self._cv:
            if self._mode == "off":
                self._counts["skipped_disabled"] += 1
                return False
            text = original_text.strip()
            if not text or len(text) < self._min_chars:
                return False
            if segment_id in self._finalized:
                self._counts["dropped_stale"] += 1
                return False
            if self._last_original.get(segment_id) == text:
                return False
            self._last_original[segment_id] = text
            self._counts["submitted"] += 1
            event = ProvisionalEvent(self._session, segment_id, self._next(segment_id),
                                     "provisional", text, "")
            self._deliver(event)
            return True

    def submit(self, segment_id: int, original_text: str) -> bool:
        with self._cv:
            if self._mode == "off":
                self._counts["skipped_disabled"] += 1
                return False
            text = original_text.strip()
            if not text or len(text) < self._min_chars:
                return False
            if segment_id in self._finalized:
                self._counts["dropped_stale"] += 1
                return False
            if self._mode == "original_preview":
                self._counts["submitted"] += 1
                event = ProvisionalEvent(self._session, segment_id, self._next(segment_id),
                                         "provisional", text, "")
                self._deliver(event)
                return True
            if self._emit_original_immediately:
                preview = ProvisionalEvent(self._session, segment_id, self._next(segment_id),
                                           "provisional", text, "")
                self._deliver(preview)
            if self._blocked():
                return False
            self._counts["submitted"] += 1
            event = ProvisionalEvent(self._session, segment_id, self._next(segment_id),
                                     "provisional", text, "")
            if self._pending_candidate is not None:
                self._counts["replaced_pending"] += 1
            self._pending_candidate = event
            self._cv.notify_all()
            return True

    def _invalidate(self, segment_id):
        if self._pending_candidate and self._pending_candidate.segment_id == segment_id:
            self._pending_candidate = None
        if self._inflight and self._inflight.segment_id == segment_id:
            self._inflight = None

    def mark_finalized(self, segment_id: int) -> None:
        with self._cv:
            self._invalidate(segment_id)
            self._active.discard(segment_id)
            self._revisions.pop(segment_id, None)
            self._last_original.pop(segment_id, None)
            self._finalized[segment_id] = None
            self._finalized.move_to_end(segment_id)
            if len(self._finalized) > 1000:
                self._finalized.popitem(last=False)

    def _cancellation(self, segment_id):
        return ProvisionalEvent(self._session, segment_id, self._next(segment_id),
                                "cancelled", "", "")

    def cancel(self, segment_id: int) -> ProvisionalEvent | None:
        with self._cv:
            self._invalidate(segment_id)
            self._last_original.pop(segment_id, None)
            self._finalized[segment_id] = None
            self._finalized.move_to_end(segment_id)
            if len(self._finalized) > 1000:
                self._finalized.popitem(last=False)
            if segment_id not in self._active:
                return None
            self._active.remove(segment_id)
            event = self._cancellation(segment_id)
            self._deliver(event)
            return event

    def reset_session(self, new_session_id: str) -> list[ProvisionalEvent]:
        with self._cv:
            events = [self._cancellation(i) for i in sorted(self._active)]
            self._active.clear()
            self._pending_candidate = self._inflight = None
            self._session = new_session_id
            self._revisions.clear()
            self._last_original.clear()
            self._finalized.clear()
            for event in events:
                self._deliver(event)
            return events

    def _drain(self, background):
        while True:
            with self._cv:
                if background:
                    self._cv.wait_for(lambda: self._stopping or self._pending_candidate is not None)
                    if self._stopping:
                        return
                candidate = self._pending_candidate
                if candidate is None:
                    return
                self._pending_candidate = None
                self._inflight = candidate
                if self._blocked():
                    self._inflight = None
                    continue
                if (self._inflight is not candidate or candidate.session_id != self._session
                        or candidate.segment_id in self._finalized
                        or self._revisions.get(candidate.segment_id) != candidate.revision):
                    self._inflight = None
                    self._counts["dropped_stale"] += 1
                    continue
            try:
                translated = self._translate(candidate.original)
            except Exception:
                with self._cv:
                    self._counts["errors"] += 1
                    self._inflight = None
                continue
            with self._cv:
                # Identity also handles resets that reuse the same session ID.
                current = self._inflight is candidate
                self._inflight = None
                sid = candidate.segment_id
                if (not current or candidate.session_id != self._session
                        or sid in self._finalized or self._revisions.get(sid) != candidate.revision):
                    self._counts["dropped_stale"] += 1
                else:
                    self._deliver(replace(candidate, translated=translated))

    def flush_sync(self) -> None:
        """Drain manually while the background worker is stopped."""
        with self._cv:
            if self._worker is not None:
                raise RuntimeError("Translation worker already running")
            self._worker = threading.current_thread()
        try:
            self._drain(False)
        finally:
            with self._cv:
                self._worker = None
                self._cv.notify_all()

    def start(self) -> None:
        with self._cv:
            if self._worker is not None or self._mode != "provisional_translate":
                return
            self._stopping = False
            self._worker = threading.Thread(target=self._run, daemon=True)
            self._worker.start()

    def _run(self):
        try:
            self._drain(True)
        finally:
            with self._cv:
                self._worker = None
                self._cv.notify_all()

    def stop(self) -> None:
        """Finish the current call and leave pending work for restart or flush."""
        with self._cv:
            worker = self._worker
            self._stopping = True
            self._cv.notify_all()
            if worker is not None and worker is not threading.current_thread():
                self._cv.wait_for(lambda: self._worker is not worker)
