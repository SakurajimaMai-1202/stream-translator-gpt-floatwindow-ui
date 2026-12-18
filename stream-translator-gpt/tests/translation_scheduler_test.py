import queue
import sys
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from stream_translator_gpt import llm_translator as engine
from stream_translator_gpt.common import TranslationTask


def task(i):
    item = TranslationTask([], (0, 1))
    item.segment_id = i
    item.transcript = f"source {i}"
    return item


def run(client, items, timeout=3, **options):
    incoming, outgoing = queue.SimpleQueue(), queue.SimpleQueue()
    for item in [*items, None]:
        incoming.put(item)
    engine.ParallelTranslator(client, timeout, False, **options).loop(incoming, outgoing)
    return list(iter(outgoing.get_nowait, None))


def client():
    return engine.LLMClient("GPT", "hy-mt2", "Translate", 3, None, False,
        model_family="hy_mt2", hy_mt2_optimizer_enabled=True, provider="llama_cpp",
        api_key="private-value", translation_target_language="English")


def test_context_and_order_match_serial_even_when_third_starts_before_first_finishes():
    def capture(width):
        model = client()
        third = threading.Event()
        snapshots = {}
        completed = []

        def translate(owner, item):
            owner._prepare_prompt(item)
            snapshots[item.segment_id] = item._family_request.previous_sources
            if item.segment_id == 1 and width == 2:
                assert third.wait(1)
            item.translation = f"result {item.segment_id}"
            completed.append(item.segment_id)
            if item.segment_id == 3:
                third.set()

        model.provider_adapter = SimpleNamespace(translate=translate)
        items = [task(i) for i in range(1, 5)]
        assert run(model, items, max_concurrency=width) == items
        if width == 2:
            assert completed[:2] == [2, 3]
        assert items[1].total_latency_ms is None
        trace = items[1].latency_trace
        trace.subtitle_delivered_at = trace.translation_retired_at + 0.2
        assert trace.metrics()["exporter_queue_ms"] == pytest.approx(200)
        assert trace.metrics()["retirement_wait_ms"] >= 0
        assert snapshots[4] == ("source 1", "source 2", "source 3")
        return snapshots, list(model.history_pairs)

    assert capture(2) == capture(1)


def test_echo_checked_against_retired_result():
    model = client()
    second = threading.Event()

    def translate(owner, item):
        owner._prepare_prompt(item)
        if item.segment_id == 1:
            assert second.wait(1)
        item.translation = "我們一起去創造還沒有人看過的景色吧。"
        second.set()

    model.provider_adapter = SimpleNamespace(translate=translate)
    first, other = task(1), task(2)
    first.transcript = "まだ誰も見たことのない景色を一緒に作りに行こう"
    other.transcript = "新たな未来"
    run(model, [first, other])
    assert first.translation
    assert other.translation_result.translation == ""
    assert other.translation_error == "context_echo_rejected"
    assert list(model.history_pairs) == [(first.transcript, first.translation)]


def test_breaker_one_probe_backoff_and_reset(monkeypatch):
    now = [10]
    monkeypatch.setattr(engine.time, "monotonic", lambda: now[0])
    breaker = engine._CircuitBreaker(3)
    for i in range(3):
        item = task(i)
        breaker.admit(item)
        breaker.record(item, True)
    assert breaker.blocked()
    for delay, failure in [(5, True), (10, False)]:
        now[0] += delay
        assert not breaker.blocked()
        probe = task(4)
        breaker.admit(probe)
        assert breaker.blocked()
        breaker.record(probe, failure)
    assert not breaker.blocked() and breaker.cooldown == 5


def test_open_breaker_skips_and_preserves_source():
    def fail(item):
        raise ConnectionError("offline")
    items = run(SimpleNamespace(translate=fail), [task(i) for i in range(4)], max_concurrency=1)
    assert items[-1].translation_error == "circuit_open"
    assert items[-1].transcript == "source 3" and items[-1].translation == ""


def test_backlog_count_age_and_deadline(capsys, monkeypatch):
    overflow = threading.Event()
    skip = engine._skip

    def observe_skip(item, reason):
        skip(item, reason)
        if item.segment_id == 4:
            overflow.set()

    monkeypatch.setattr(engine, "_skip", observe_skip)
    sent = []

    def translate(item):
        sent.append(item.segment_id)
        if item.segment_id == 1:
            assert overflow.wait(1)
        item.translation = "ok"

    model = SimpleNamespace(translate=translate)
    items = run(model, [task(i) for i in range(1, 16)], max_concurrency=1, backlog_limit=1)
    assert sent == [1, 15]
    assert all(item.translation_error == "translation_backlog" for item in items[1:-1])
    assert "[WARNING]" in capsys.readouterr().err
    for age, reason in [(21, "translation_backlog"), (4, "translation_timeout")]:
        item = task(4)
        item.translation_queued_at = time.perf_counter() - age
        assert run(model, [item])[0].translation_error == reason
    assert sent == [1, 15]


def test_fresh_retry_only_once_with_remaining_timeout_and_masked_chain(monkeypatch, capsys):
    calls, closed, limits = [], [], []

    class Fake:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=self)

        def with_options(self, **kwargs):
            calls.append((self, kwargs["timeout"]))
            return self

        def create(self, **kwargs):
            raise ConnectionError("private-value") from httpx.ConnectError("https://host/?token=hidden")

        def close(self):
            closed.append(self)

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=Fake))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: limits.append(kwargs["limits"]))
    model = client()
    model._openai_clients[model.api_key] = Fake()
    item = task(1)
    item.translation_queued_at = time.perf_counter() - 1
    run(model, [item])
    assert len(calls) == 2 and calls[0][0] is not calls[1][0]
    assert 0 < calls[1][1] <= calls[0][1] <= 2.01
    assert item.keepalive_retry_count == 1 and item.translation_retry_count == 0
    assert limits[0].keepalive_expiry == 4 and len(closed) == 2
    log = capsys.readouterr().err
    assert "ConnectionError" in log and "ConnectError" in log and "attempt=1" in log
    assert "private-value" not in log and "hidden" not in log


def test_status_error_is_masked_and_does_not_open_breaker(capsys):
    item = task(1)
    item._llm_latency_started_at = time.perf_counter()
    exc = httpx.HTTPStatusError("Authorization: Bearer other-key api_key=token123",
        request=httpx.Request("POST", "https://host/"), response=httpx.Response(401))
    engine._log_failure(item, exc, None)
    captured = capsys.readouterr()
    assert captured.out == "[ERROR] GPT 翻譯錯誤: HTTP 401\n"
    log = captured.err
    assert "[ERROR]" in log and "status=401" in log and "elapsed_ms=" in log
    assert "other-key" not in log and "token123" not in log
    assert not engine._transport_failure(exc)


def test_echo_repair_uses_original_source_snapshot():
    model = client()
    items = [task(i) for i in range(1, 4)]
    items[0].transcript = "まだ誰も見たことのない景色を一緒に作りに行こう"
    items[1].transcript = "新たな未来"
    snapshots = []

    def translate(owner, item):
        owner._prepare_prompt(item)
        if item.segment_id == 2:
            snapshots.append(item._family_request.previous_sources)
        item.translation = ("我們一起去創造還沒有人看過的景色吧。"
                            if item.segment_id < 3 and item._translation_attempts == 1
                            else f"new answer {item.segment_id}")

    model.provider_adapter = SimpleNamespace(translate=translate)
    incoming, outgoing = queue.SimpleQueue(), queue.SimpleQueue()
    for item in [*items, None]:
        incoming.put(item)
    engine.ParallelTranslator(model, 3, True).loop(incoming, outgoing)
    assert list(iter(outgoing.get_nowait, None)) == items
    assert snapshots == [(items[0].transcript,)] * 2
    assert items[1].translation == "new answer 2"
    assert model.hy_mt2_context.snapshot() == tuple(item.transcript for item in items)


@pytest.mark.parametrize("error,headers", [
    (httpx.ReadError, False), (httpx.RemoteProtocolError, False),
    (httpx.ConnectError, True), (httpx.ReadError, True),
])
def test_no_keepalive_replay_after_possible_send(monkeypatch, error, headers):
    calls = []

    class Fake:
        def __init__(self, http_client, **kwargs):
            self.hook = http_client.event_hooks["response"][0]
            self.chat = SimpleNamespace(completions=self)
            self.close = http_client.close

        def with_options(self, **kwargs):
            return self

        def create(self, **kwargs):
            calls.append(self)
            if len(calls) == 1:
                raise ValueError("warm up")
            if headers:
                self.hook(httpx.Response(200))
            raise error("disconnect")

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=Fake))
    run(client(), [task(1), task(2)], max_concurrency=1)
    assert len(calls) == 2 and calls[0] is calls[1]


def test_deadline_and_late_worker_do_not_trip_breaker():
    release = threading.Event()
    done = threading.Event()
    calls = []

    def translate(item):
        calls.append(item.segment_id)
        if item.segment_id == 1:
            release.wait(2)
            item.translation = "late"
            done.set()
        elif item.segment_id == 2:
            raise ValueError("401")
        else:
            item.translation = "ok"

    incoming, outgoing = queue.SimpleQueue(), queue.SimpleQueue()
    translator = engine.ParallelTranslator(SimpleNamespace(translate=translate), .15, False,
                                           deadline_floor=.01, breaker_threshold=1)
    thread = threading.Thread(target=translator.loop, args=(incoming, outgoing), daemon=True)
    thread.start()
    incoming.put(task(1))
    second = task(2)
    second.translation_queued_at = time.perf_counter() - .05
    incoming.put(second)
    first = outgoing.get(timeout=2)
    assert outgoing.get(timeout=2).translation_error == "ValueError"
    release.set()
    assert done.wait(1)
    incoming.put(task(3))
    incoming.put(None)
    thread.join(2)
    assert not thread.is_alive()
    assert outgoing.get_nowait().translation == "ok" and outgoing.get_nowait() is None
    assert first._translation_expired and not first.translation and not translator.breaker.until


def test_floor_timeout_and_transport_status():
    item = task(1)
    item.translation_queued_at = time.perf_counter() - 2
    assert run(SimpleNamespace(translate=lambda t: pytest.fail("sent")), [item])[0]._translation_expired
    assert item._translation_attempts == 0
    for status in (500, 502, 503):
        assert engine._transport_failure(httpx.HTTPStatusError("failed",
            request=httpx.Request("POST", "https://host/"), response=httpx.Response(status)))
    assert engine._masked("socks4://user:pass@host socks5://user:pass@host") == "*** ***"


def test_steady_arrivals_below_capacity_and_shortened_timeouts():
    incoming, outgoing = queue.SimpleQueue(), queue.SimpleQueue()

    def translate(item):
        time.sleep(.002)
        if item.segment_id < 4:
            engine._remaining(item, 30)
            raise httpx.ReadTimeout("shortened deadline")
        item.translation = "ok"

    translator = engine.ParallelTranslator(SimpleNamespace(translate=translate), 3, False)
    thread = threading.Thread(target=translator.loop, args=(incoming, outgoing), daemon=True)
    thread.start()
    for i in range(1, 15):
        item = task(i)
        item.translation_queued_at = time.perf_counter() - 1
        incoming.put(item)
        time.sleep(.01)
    incoming.put(None)
    thread.join(2)
    results = list(iter(outgoing.get_nowait, None))
    assert len(results) == 14 and all(t.translation == "ok" for t in results[3:])
    assert all(t._translation_expired for t in results[:3])
    assert translator.breaker.generation == 0


def test_echo_restores_candidate_and_reports_rejection(monkeypatch):
    model = client()
    logged, replayed, audited = [], [], []
    monkeypatch.setattr(engine.request_log, "log_attempt",
                        lambda owner, item, ms: logged.append(item._attempt_validation))
    model.replay_response_hook = lambda item, event: replayed.append(event)
    model.glossary_auditor = SimpleNamespace(audit=lambda item: audited.append(item.translation))
    item = task(2)
    item.transcript = "新たな未来"
    model.submit_source(item)
    item._translation_attempts = 2
    item._family_failure_reasons = ("fixed_term_missing",)
    item._family_term_candidate = "saved candidate"
    item._family_term_candidate_session = model._context_generation
    echo = "我們一起去創造還沒有人看過的景色吧。"
    model.history_pairs.append(("まだ誰も見たことのない景色を一緒に作りに行こう", echo))

    def translate(owner, current):
        owner._prepare_prompt(current)
        current.translation = echo
        current._pending_replay = {}

    model.provider_adapter = SimpleNamespace(translate=translate)
    model.translate(item)
    model.retire_translation(item)
    reason = "context_echo_rejected"
    assert item.translation_result.translation == "saved candidate"
    assert logged == [(reason,)] and replayed == [{"output_validation_reason": reason}]
    assert audited == ["saved candidate"] and reason in item._family_failure_reasons
