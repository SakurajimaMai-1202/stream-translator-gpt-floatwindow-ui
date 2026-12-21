from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from threading import Event
from unittest.mock import Mock

import pytest

from stream_translator_gpt.provisional_translator import (
    ProvisionalStats,
    ProvisionalTranslatorController,
)


def translation(events, fn=str.upper, **kwargs):
    return ProvisionalTranslatorController(
        mode="provisional_translate", translate_fn=fn, emit_fn=events.append, **kwargs
    )


def test_default_disabled_and_invalid_mode():
    fn = Mock()
    controller = ProvisionalTranslatorController(translate_fn=fn, emit_fn=fn)
    for text in ("", "hello"):
        assert not controller.submit(1, text)
    controller.flush_sync()
    assert controller.stats() == ProvisionalStats(skipped_disabled=2)
    fn.assert_not_called()
    with pytest.raises(ValueError):
        ProvisionalTranslatorController(mode="unknown")


def test_preview_is_immediate_and_display_only():
    events = []
    fn = Mock()
    controller = ProvisionalTranslatorController(
        mode="original_preview", translate_fn=fn, emit_fn=events.append
    )
    for text in ("", "    ", " abc "):
        assert not controller.submit(1, text)
    assert controller.submit(1, "字幕預覽")
    event, = events
    assert event.original == "字幕預覽"
    assert event.state == "provisional" and event.translated == ""
    assert event.export_eligible is event.context_eligible is False
    with pytest.raises(FrozenInstanceError):
        event.export_eligible = True
    fn.assert_not_called()


def test_payload_revisions_and_latest_slot():
    events = []
    fn = Mock(side_effect=str.upper)
    controller = translation(events, fn)
    controller.submit(1, "first")
    controller.submit(1, "second")
    controller.flush_sync()
    fn.assert_called_once_with("second")
    assert json.loads(json.dumps(events[0].to_payload())) == {
        "session_id": "session-1", "segment_id": 1, "revision": 2,
        "state": "provisional", "original": "second", "translated": "SECOND",
    }
    controller.submit(1, "third")
    controller.flush_sync()
    assert events[-1].revision == 3
    assert controller.stats() == ProvisionalStats(submitted=3, emitted=2, replaced_pending=1)


def test_primary_busy_at_admission_and_dispatch():
    fn = Mock()
    controller = translation([], fn, is_primary_busy=Mock(side_effect=[True, False, True]))
    assert not controller.submit(1, "skip")
    assert controller.submit(1, "queued")
    controller.flush_sync()
    fn.assert_not_called()
    assert controller.stats() == ProvisionalStats(submitted=1, skipped_busy=2)


def test_pending_only_cancellation_and_finalization():
    fn = Mock()
    controller = translation([], fn)
    controller.submit(1, "cancel")
    assert controller.cancel(1) is None
    controller.flush_sync()
    controller.submit(2, "final")
    controller.mark_finalized(2)
    controller.flush_sync()
    assert not controller.submit(2, "late")
    assert controller.stats().dropped_stale == 1
    fn.assert_not_called()


@pytest.mark.parametrize("action", ["final", "cancel", "reset", "supersede", "reuse"])
def test_inflight_revocation(action):
    entered, release = Event(), Event()
    events, calls = [], []

    def translate(text):
        calls.append(text)
        if text == "slow":
            entered.set()
            if not release.wait(5):
                raise TimeoutError
        return text.upper()

    controller = translation(events, translate)
    controller.submit(1, "visible")
    controller.flush_sync()
    controller.start()
    controller.start()
    try:
        controller.submit(1, "slow")
        assert entered.wait(5)
        if action == "final":
            controller.mark_finalized(1)
            assert controller.cancel(1) is None
        elif action == "cancel":
            cancelled = controller.cancel(1)
            assert cancelled == events[-1]
            assert cancelled.state == "cancelled" and cancelled.revision == 3
            assert cancelled.original == cancelled.translated == ""
            assert controller.cancel(1) is None
        elif action in ("reset", "reuse"):
            session = "session-2" if action == "reset" else "session-1"
            cancelled = controller.reset_session(session)
            assert cancelled == events[1:]
            assert cancelled[0].session_id == "session-1"
            assert cancelled[0].state == "cancelled"
            controller.submit(1, "fresh")
        else:
            controller.submit(2, "discard")
            controller.submit(1, "latest")
            assert controller.stats().replaced_pending == 1
        assert calls == ["visible", "slow"]
    finally:
        release.set()
        controller.stop()
    controller.flush_sync()
    assert controller.stats().dropped_stale == 1
    assert controller.stats().errors == 0
    assert all(event.original != "slow" for event in events)
    if action == "supersede":
        assert events[-1].original == "latest" and events[-1].revision == 3
    elif action in ("reset", "reuse"):
        assert events[-1].session_id == session and events[-1].revision == 1
        assert events[-1].translated == "FRESH"
    else:
        assert len(events) == (2 if action == "cancel" else 1)


def test_reset_cancels_only_visible_unfinalized_segments():
    events = []
    controller = translation(events)
    for sid in range(3):
        controller.submit(sid, "visible")
        controller.flush_sync()
    controller.mark_finalized(1)
    controller.submit(3, "pending")
    cancelled = controller.reset_session("session-2")
    controller.flush_sync()
    assert [event.segment_id for event in cancelled] == [0, 2]
    assert events[3:] == cancelled
    assert controller.stats().cancelled == 2
    assert controller.submit(1, "again")


def test_translation_failure_is_recoverable():
    events = []
    controller = translation(events, Mock(side_effect=[ValueError(), "OK"]))
    for text in ("failure", "retry"):
        controller.submit(1, text)
        controller.flush_sync()
    assert [event.translated for event in events] == ["OK"]
    assert controller.stats() == ProvisionalStats(submitted=2, errors=1, emitted=1)
