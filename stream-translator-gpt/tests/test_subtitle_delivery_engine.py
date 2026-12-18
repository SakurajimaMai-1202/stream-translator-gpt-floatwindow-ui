import io
import json
import queue

import numpy as np

from stream_translator_gpt import common
from stream_translator_gpt.subtitle_segmenter import SubtitleSegmenter
from stream_translator_gpt.subtitle_sharing import SubtitleShareServer


def test_immediate_original_and_sequence(monkeypatch):
    sink = io.StringIO()
    monkeypatch.setattr(common, "_event_stdout", sink)
    monkeypatch.setenv("STREAM_TRANSLATOR_STRUCTURED_ORIGINAL", "1")
    task = common.TranslationTask(np.zeros(512, dtype=np.float32), (0.0, 1.0))
    task.segment_id = 42
    task.transcript = "Hello world."
    inputs = queue.SimpleQueue()
    inputs.put(task)
    inputs.put(None)
    SubtitleSegmenter(print_result=True, output_timestamps=True, assembler_enabled=False).loop(
        inputs, queue.SimpleQueue())
    common.emit_subtitle_event({"segment_id": 42, "translated": "Hi"})
    first, last = [json.loads(line.removeprefix(common.SUBTITLE_EVENT_PREFIX))
                   for line in sink.getvalue().splitlines()]
    assert first["original"] == task.transcript and first["segment_id"] == 42
    assert last["event_seq"] == first["event_seq"] + 1


def test_share_filters_history_and_live():
    server = SubtitleShareServer()
    server.begin_task("task", None)
    live, _, _ = server.subscribe("task")
    server.publish_subtitle("task", {"original": "visible", "trace_id": "private",
                                    "translation_provider": "private", "asr_queue_ms": 42,
                                    "latency_window": {"private": True}})
    _, history, _ = server.subscribe("task")
    assert history == [live.get_nowait()]
    assert history[0]["data"] == {"original": "visible"}
    assert history[0]["id"] == 1


def test_backend_stop_polls_until_broken_pipe(monkeypatch):
    import ctypes
    import sys
    import threading
    from types import SimpleNamespace
    import stream_translator_gpt.main as engine

    calls = []
    stopped = threading.Event()

    def peek(handle, *args):
        calls.append(handle)
        return len(calls) < 5

    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(get_osfhandle=lambda fd: 123 + fd))
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: SimpleNamespace(PeekNamedPipe=peek),
                        raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 109, raising=False)
    env = {}
    monkeypatch.setattr(engine, "os", SimpleNamespace(name="nt", environ=env))
    monkeypatch.setattr(engine, "time", SimpleNamespace(sleep=calls.append))
    engine._watch_backend_stop(stopped.set)
    assert not stopped.is_set() and not calls
    env["STREAM_TRANSLATOR_STOP_ON_EOF"] = "1"
    engine._watch_backend_stop(stopped.set)
    assert stopped.wait(2)
    assert calls == [123, 0.1, 123, 0.1, 123]


def test_share_handler_resume_and_gap(monkeypatch):
    from stream_translator_gpt import subtitle_sharing as sharing
    monkeypatch.setattr(sharing, "MAX_HISTORY_EVENTS", 2)
    server = SubtitleShareServer()
    server.begin_task("task", None)
    for i in range(5):
        server.publish_subtitle("task", {"original": str(i)})
    server.finish_task("task", 0)
    handler = object.__new__(sharing.SubtitleShareRequestHandler)
    handler.share_server = server
    handler.path = "/api/translation/stream/task?since=0"
    handler.send_response = handler.send_header = handler.end_headers = lambda *args: None
    for cursor, ids in [(4, [5]), (1, [4, 5])]:
        handler.headers = {"Last-Event-ID": str(cursor)}
        events = []
        handler._write_sse_event = events.append
        handler._handle_stream("task")
        assert [e["id"] for e in events if "id" in e] == ids
        if cursor == 1:
            assert events[0] == {"event": "status", "data": {"code": "replay_gap", "missing": 2}}
        assert events[-1]["data"]["status"] == "completed"
