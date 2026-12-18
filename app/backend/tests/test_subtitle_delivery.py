import asyncio
import logging
import subprocess
import threading
from types import SimpleNamespace

import pytest

from backend import public_app
from backend.core import translator


def test_segment_summary_and_sequence_gap(caplog):
    ctx = translator.TranslationContext({}, "gap")
    for seq in (1, 4):
        ctx._broadcast({"type": "subtitle", "data": {
            "segment_id": 9, "event_seq": seq, "original": "a",
            "translated": "b" if seq == 4 else "",
        }})
    assert ctx._summary.total == 1
    assert "event_seq gap 2..3" in caplog.text


def test_order_and_replay():
    async def run():
        for _ in range(20):
            ctx = translator.TranslationContext({}, "order")
            ctx.running = True
            streams = [ctx.stream_output() for _ in range(2)]
            for stream in streams:
                await anext(stream)

            def produce():
                for n in range(100):
                    ctx._broadcast({"type": "subtitle", "data": {"segment_id": n}})
                ctx._broadcast({"type": "status", "data": {"status": "completed"}})

            await asyncio.to_thread(produce)
            for stream in streams:
                events = [event async for event in stream]
                assert [event["data"]["segment_id"] for event in events[:-1]] == list(range(100))
                assert events[-1]["data"]["status"] == "completed"
            replay = [event async for event in ctx.stream_output(since=0)]
            assert [event async for event in ctx.stream_output()][1:] == replay[1:]
            assert replay[1]["data"] == {"code": "replay_gap", "missing": 36}
            assert [event["id"] for event in replay[2:-1]] == list(range(37, 101))
    asyncio.run(asyncio.wait_for(run(), 10))


def test_skip_callback_outside_subscription_lock():
    ctx = translator.TranslationContext({}, "skip")
    results = []
    ctx._summary.on_skip = lambda *_: results.append(ctx._subscriber_lock._is_owned())
    ctx._broadcast({"type": "subtitle", "data": {"translation_status": "skipped"}})
    assert results == [False]


def test_cursor_validation():
    from stream_translator_gpt.subtitle_cursor import parse_subtitle_cursor

    for invalid in (None, "", "-1", "+2", " 3", "\uff11", "1" * 21):
        assert parse_subtitle_cursor(invalid) is None
    assert parse_subtitle_cursor("0") == 0
    assert parse_subtitle_cursor("9" * 20) == 10**20 - 1


def test_subscriber_drop_count(caplog):
    q = translator._SubscriberQueue(maxsize=1)
    for _ in range(5):
        q.enqueue_bounded({"type": "subtitle", "data": {}})
    assert q.drops == 4
    assert caplog.text.count("Subscriber") == 1


def test_public_resume_filters_metadata(monkeypatch):
    ctx = translator.TranslationContext({}, "public")
    monkeypatch.setattr(public_app, "get_task", lambda _: ctx)
    monkeypatch.setattr(public_app, "_is_subtitle_sharing_enabled", lambda: True)
    for text in ("old", "new"):
        ctx._broadcast({"type": "subtitle", "data": {
            "original": text, "trace_id": "private", "translation_model": "private",
            "asr_queue_ms": 123, "latency_window": {"private": True},
        }})
    ctx._broadcast({"type": "status", "data": {"status": "completed"}})

    async def read():
        request = SimpleNamespace(headers={"last-event-id": "1"})
        response = await public_app.public_stream_subtitles("public", request)
        return "".join([piece async for piece in response.body_iterator])

    body = asyncio.run(read())
    assert "id: 2" in body and "new" in body and "old" not in body
    assert "private" not in body and "asr_queue" not in body and "trace_id" not in body


def test_stop_drains_before_windows_kill(monkeypatch):
    calls = []

    def wait(timeout):
        calls.append(timeout)
        raise subprocess.TimeoutExpired("fake", timeout)

    ctx = translator.TranslationContext({}, "stop")
    ctx.process = SimpleNamespace(pid=1, poll=lambda: None, wait=wait,
                                  stdin=SimpleNamespace(close=lambda: calls.append("EOF")))
    monkeypatch.setattr(translator, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(translator, "kill_process_tree", lambda process, job, timeout=None: calls.append("kill"))
    ctx._stop_processes()
    assert calls == ["EOF", 3, "kill"]


def test_command_summary(caplog):
    with caplog.at_level(logging.INFO):
        translator._log_command_args(["--cookies", "private/path", "--translation_glossary",
                                      '["private term"]', "--model", "tiny", "https://private"])
        for source in ("loopback", "device"):
            translator._log_command_args([source])
            assert source in caplog.text
    assert "private" not in caplog.text
    assert "tiny" in caplog.text and "glossary_entries" in caplog.text


def test_stop_waits_for_readers_and_summary(monkeypatch):
    ctx = translator.TranslationContext({}, "drain")
    ctx.running = True
    exited = threading.Event()
    calls = []

    def close():
        calls.append(("EOF", ctx.running))
        exited.set()

    def reader(name):
        def run():
            assert exited.wait(3)
            calls.append(name)
            if name == "stdout":
                ctx._broadcast({"type": "subtitle", "data": {"original": "last"}})
        thread = threading.Thread(target=run)
        thread.start()
        return thread

    ctx.process = SimpleNamespace(poll=lambda: 0 if exited.is_set() else None,
                                  stdin=SimpleNamespace(close=close), wait=exited.wait)
    monkeypatch.setattr(ctx._summary, "finish", lambda: calls.append("finish"))
    broadcast = ctx._broadcast

    def record(event):
        calls.append(event["type"])
        broadcast(event)

    monkeypatch.setattr(ctx, "_broadcast", record)
    ctx._wait_thread = threading.Thread(target=ctx._wait_process,
                                        args=(reader("stdout"), reader("stderr")), daemon=True)
    ctx._wait_thread.start()
    asyncio.run(ctx.stop())
    assert calls[0] == ("EOF", True)
    assert sorted(calls[1:4]) == ["stderr", "stdout", "subtitle"]
    assert calls[4:] == ["status", "finish"]
    assert not ctx.running and not ctx._wait_thread.is_alive()


def test_stuck_reader_still_ends_stream(monkeypatch):
    ctx = translator.TranslationContext({}, "stuck")
    ctx.process = SimpleNamespace(poll=lambda: 0)
    calls = []
    reader = SimpleNamespace(join=lambda timeout: calls.append(timeout), is_alive=lambda: True)
    monkeypatch.setattr(translator, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(translator, "kill_process_tree",
                        lambda process, timeout, job: calls.append("kill"))
    ctx._wait_process(reader, reader)
    assert 0 <= calls[1] <= calls[0] <= 10 and len(calls) == 2
    assert ctx._terminal["data"]["status"] == "completed"


def test_reconnect_during_production():
    async def run():
        ctx = translator.TranslationContext({}, "resume")
        first = ctx.stream_output()
        await anext(first)
        resume = threading.Event()

        def produce():
            for n in range(80):
                if n == 40:
                    assert resume.wait(3)
                ctx._broadcast({"type": "subtitle", "data": {"segment_id": n}})
            ctx._broadcast({"type": "status", "data": {"status": "completed"}})

        producer = asyncio.create_task(asyncio.to_thread(produce))
        last = await anext(first)
        await first.aclose()
        second = ctx.stream_output(since=last["id"])
        await anext(second)
        resume.set()
        events = [event async for event in second]
        await producer
        assert [event["id"] for event in events[:-1]] == list(range(2, 81))
        assert events[-1]["data"]["status"] == "completed"

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize(("header", "query"), [("2", "0"), ("-2", "2"), (None, "2")])
def test_admin_resume(monkeypatch, header, query):
    from backend.api import translation
    ctx = translator.TranslationContext({}, "admin")
    monkeypatch.setattr(translation, "get_task", lambda _: ctx)
    for segment in range(4):
        ctx._broadcast({"type": "subtitle", "data": {"segment_id": segment}})
    ctx._broadcast({"type": "status", "data": {"status": "completed"}})

    async def read():
        request = SimpleNamespace(
            headers={"last-event-id": header} if header is not None else {},
            query_params={"since": query},
        )
        response = await translation.stream_subtitles("admin", request)
        return "".join([piece async for piece in response.body_iterator])

    body = asyncio.run(read())
    assert "retry: 3000" in body
    assert [line for line in body.splitlines() if line.startswith("id:")] == ["id: 3", "id: 4"]
    assert body.count("event: subtitle") == 2


def test_health_timer_while_stalled(monkeypatch, caplog):
    now = [0]
    summary = translator._SubtitleSummary("idle", clock=lambda: now[0])
    summary.report_drops(3)
    ready = threading.Event()

    def wait(delay):
        if now[0]:
            ready.set()
            return True
        now[0] += delay
        return False

    monkeypatch.setattr(summary.stop_timer, "wait", wait)
    with caplog.at_level(logging.INFO, logger=translator.logger.name):
        summary.start_timer()
        assert ready.wait(2)
    assert caplog.text.count("no subtitles for 60 s") == 1
    assert "subtitles=0" in caplog.text and "asr_drops=3" in caplog.text
    summary.finish()


def test_health_outcomes_deduplicate(caplog):
    summary = translator._SubtitleSummary("outcomes")
    skips = []
    summary.on_skip = lambda data, status: skips.append(status)
    for segment, status, latency in [(1, "failed", 20), (2, "failed", None),
                                     (3, "timeout", 100), (3, "timeout", 100)]:
        summary.add(dict(segment_id=segment, translation_status=status,
                         llm_latency_ms=latency, original="private"))
    with caplog.at_level(logging.INFO, logger=translator.logger.name):
        summary.finish()
    assert skips == ["skipped", "timeout"]
    assert "translation_failures=1 translation_skips=2" in caplog.text
    assert "private" not in caplog.text


def test_stop_timeout_seals_summary(monkeypatch):
    ctx = translator.TranslationContext({}, "timeout")
    ctx.running = True
    ctx.process = SimpleNamespace(poll=lambda: 0)
    release = threading.Event()
    finishes = []
    monkeypatch.setattr(ctx._summary, "finish", lambda: finishes.append(True))

    def late_reader():
        if release.wait(9):
            ctx._broadcast({"type": "subtitle", "data": {"segment_id": 1, "original": "late"}})

    reader = threading.Thread(target=late_reader)
    stderr = threading.Thread(target=lambda: None)
    reader.start()
    stderr.start()
    ctx._wait_thread = threading.Thread(target=ctx._wait_process, args=(reader, stderr))
    ctx._wait_thread.start()

    async def run():
        stream = ctx.stream_output()
        await anext(stream)
        await asyncio.wait_for(ctx.stop(), 5.3)
        assert ctx._wait_thread.is_alive()
        assert [event async for event in stream] == [ctx._terminal]

    try:
        asyncio.run(asyncio.wait_for(run(), 6))
    finally:
        release.set()
        ctx._wait_thread.join(2)
    assert not ctx._wait_thread.is_alive()
    assert ctx._terminal["data"]["status"] == "completed"
    assert not ctx._history and ctx._summary.total == 0 and finishes == [True]


def test_sequence_high_water_mark(caplog):
    ctx = translator.TranslationContext({}, "seq")
    for seq in (1, 2, 2, 1, 3):
        ctx._broadcast({"type": "subtitle", "data": {"event_seq": seq}})
    assert "duplicate" in caplog.text and "regression" in caplog.text
    assert "event_seq gap" not in caplog.text
