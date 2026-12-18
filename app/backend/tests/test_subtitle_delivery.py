import asyncio
import logging
import subprocess
import threading
from types import SimpleNamespace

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
            assert [event["id"] for event in replay[1:-1]] == list(range(37, 101))
    asyncio.run(asyncio.wait_for(run(), 10))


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
    monkeypatch.setattr(translator, "kill_process_tree", lambda process, job: calls.append("kill"))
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
        def join(timeout):
            calls.append(name)
            if name == "stdout":
                ctx._broadcast({"type": "subtitle", "data": {"original": "last"}})
        return SimpleNamespace(join=join, is_alive=lambda: False)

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
    assert calls == [("EOF", True), "stdout", "subtitle", "stderr", "status", "finish"]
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
    assert 0 <= calls[1] <= calls[0] <= 10 and calls[2] == "kill"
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
