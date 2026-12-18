import json
import queue
import threading
import time
from types import SimpleNamespace

import numpy as np

from stream_translator_gpt.common import TranslationTask
from stream_translator_gpt.llm_translator import LLMClient, ParallelTranslator
from stream_translator_gpt.result_exporter import ResultExporter
from stream_translator_gpt.subtitle_segmenter import SubtitleSegmenter, remove_text_overlap
from stream_translator_gpt.translation_policy import (
    TranslationRequest,
    create_prompt_strategy,
    get_capabilities,
    parse_translation_output,
    resolve_model_family,
    resolve_output_format,
)


def test_hymt2_policy_uses_single_user_prompt_and_plain_text():
    family = resolve_model_family("hy_mt2", "localllm", "openai_compatible")
    capabilities = get_capabilities(family)
    output_format = resolve_output_format("json", capabilities)
    strategy = create_prompt_strategy(
        family,
        "將以下日文翻譯為繁體中文，只輸出翻譯結果，不要額外解釋",
        output_format,
    )

    prepared = strategy.prepare(TranslationRequest(
        segment_id=7,
        source_text="今日はマリーと遊びます",
        previous_original="昨日は雨でした",
        glossary={"マリー": "瑪麗", "未出現": "ignored"},
    ))

    assert prepared.system_instruction is None
    assert prepared.output_format == "text"
    assert "マリー 翻译成 瑪麗" in prepared.user_content
    assert "昨日は雨でした" in prepared.user_content
    assert "繁體中文" in prepared.user_content
    assert prepared.temperature == 0.7
    assert prepared.top_p == 0.6
    assert prepared.top_k == 20
    assert prepared.repetition_penalty == 1.05


def test_model_family_auto_detection_and_output_parsing():
    assert resolve_model_family("auto", "Tencent-Hunyuan/Hy-MT2-7B", "openai_compatible") == "hy_mt2"
    for model in ("tencent/Hy-MT3-7B", "HYMT3-1.8B", "hy_mt3-7b"):
        assert resolve_model_family("auto", model, "openai_compatible") == "hy_mt2"
    assert resolve_model_family("HyMT3", "localllm", "openai_compatible") == "hy_mt2"
    assert resolve_model_family("auto", "gemma", "openai_compatible") == "generic_chat"
    assert resolve_model_family("auto", "gpt-5-mini", "openai") == "structured_api"
    assert parse_translation_output('```json\n{"translation":"測試"}\n```', "json") == "測試"
    assert parse_translation_output("純文字翻譯", "text") == "純文字翻譯"


class _DelayedClient:
    def translate(self, task):
        time.sleep({1: 0.08, 2: 0.01}.get(task.segment_id, 0.01))
        task.translation = f"translated-{task.segment_id}"
        task.llm_latency_ms = 1.0
        task._translation_inflight = False


def _task(segment_id: int) -> TranslationTask:
    task = TranslationTask(np.zeros(512, dtype=np.float32), (0.0, 1.0))
    task.segment_id = segment_id
    task.transcript = f"source-{segment_id}"
    return task


def test_parallel_translator_commits_completed_tasks_in_segment_order():
    translator = ParallelTranslator(
        llm_client=_DelayedClient(),
        timeout=2,
        retry_if_translation_fails=False,
        max_concurrency=2,
    )
    input_queue = queue.SimpleQueue()
    output_queue = queue.SimpleQueue()
    for segment_id in (1, 2):
        input_queue.put(_task(segment_id))
    input_queue.put(None)

    worker = threading.Thread(target=translator.loop, args=(input_queue, output_queue))
    worker.start()
    worker.join(timeout=3)

    assert not worker.is_alive()
    assert output_queue.get().segment_id == 1
    assert output_queue.get().segment_id == 2
    assert output_queue.get() is None


def test_parallel_translator_delivers_without_100ms_polling_delay():
    translator = ParallelTranslator(
        llm_client=_DelayedClient(),
        timeout=2,
        retry_if_translation_fails=False,
        max_concurrency=1,
    )
    input_queue = queue.SimpleQueue()
    output_queue = queue.SimpleQueue()
    input_queue.put(_task(2))
    input_queue.put(None)

    started_at = time.perf_counter()
    translator.loop(input_queue, output_queue)
    elapsed = time.perf_counter() - started_at

    assert output_queue.get().segment_id == 2
    assert output_queue.get() is None
    assert elapsed < 0.08


def test_single_worker_starts_pending_task_when_previous_task_completes():
    first_started = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()

    class _ControlledClient:
        def translate(self, task):
            if task.segment_id == 1:
                first_started.set()
                release_first.wait(timeout=2)
            else:
                second_started.set()
            task.translation = f"translated-{task.segment_id}"
            task.llm_latency_ms = 1.0
            task._translation_inflight = False

    translator = ParallelTranslator(
        llm_client=_ControlledClient(),
        timeout=2,
        retry_if_translation_fails=False,
        max_concurrency=1,
    )
    input_queue = queue.SimpleQueue()
    output_queue = queue.SimpleQueue()
    worker = threading.Thread(target=translator.loop, args=(input_queue, output_queue))
    worker.start()

    input_queue.put(_task(1))
    assert first_started.wait(timeout=1)
    input_queue.put(_task(2))
    time.sleep(0.02)  # allow the second input event to become pending
    release_first.set()

    assert second_started.wait(timeout=1), "pending task waited for a third input event"
    input_queue.put(None)
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert output_queue.get().segment_id == 1
    assert output_queue.get().segment_id == 2
    assert output_queue.get() is None


def test_timed_out_worker_keeps_concurrency_slot_until_provider_returns():
    first_started = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()

    class _HangingClient:
        def translate(self, task):
            if task.segment_id == 1:
                first_started.set()
                release_first.wait(timeout=2)
            else:
                second_started.set()
            task.translation = f"translated-{task.segment_id}"
            task.llm_latency_ms = 1.0
            task._translation_inflight = False

    translator = ParallelTranslator(
        llm_client=_HangingClient(),
        timeout=0.05,
        deadline_floor=0,
        retry_if_translation_fails=False,
        max_concurrency=1,
    )
    input_queue = queue.SimpleQueue()
    output_queue = queue.SimpleQueue()
    worker = threading.Thread(target=translator.loop, args=(input_queue, output_queue))
    worker.start()
    input_queue.put(_task(1))
    assert first_started.wait(timeout=1)
    input_queue.put(_task(2))

    first_result = output_queue.get(timeout=1)
    assert first_result.segment_id == 1
    assert not second_started.wait(timeout=0.1)

    expired = output_queue.get(timeout=1)
    assert expired.segment_id == 2 and expired.translation_error == "translation_timeout"
    release_first.set()
    input_queue.put(_task(3))
    assert second_started.wait(timeout=1)
    input_queue.put(None)
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert first_result._translation_expired and not first_result.translation
    assert expired._translation_expired
    assert output_queue.get().segment_id == 3
    assert output_queue.get() is None


def test_llm_client_reuses_openai_client_for_same_api_key(monkeypatch):
    created_clients = []

    class _Completions:
        @staticmethod
        def create(**_kwargs):
            message = type("Message", (), {"content": "譯文"})()
            choice = type("Choice", (), {"message": message})()
            return type("Completion", (), {"choices": [choice], "usage": None})()

    class _FakeOpenAI:
        def __init__(self, **kwargs):
            created_clients.append(kwargs)
            self.chat = type("Chat", (), {"completions": _Completions()})()

    monkeypatch.setattr("openai.OpenAI", _FakeOpenAI)
    monkeypatch.setattr("httpx.Client", lambda **kwargs: ("http-client", kwargs))
    monkeypatch.setattr(
        "stream_translator_gpt.llm_translator.ApiKeyPool.use_openai_api",
        lambda: None,
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    client = LLMClient(
        llm_type=LLMClient.LLM_TYPE.GPT,
        model="hy-mt2-test",
        prompt="翻譯成繁體中文",
        history_size=0,
        proxy="",
        use_json_result=False,
        provider="openai_compatible",
    )

    client.translate(_task(1))
    client.translate(_task(2))

    assert len(created_clients) == 1


def test_paired_exporter_keeps_original_only_task_with_empty_translation(tmp_path):
    received = []
    exporter = ResultExporter(
        cqhttp_url=None,
        cqhttp_token=None,
        discord_webhook_url=None,
        telegram_token=None,
        telegram_chat_id=None,
        output_file_path=str(tmp_path / "captions.srt"),
        proxy=None,
        output_whisper_result=True,
        output_timestamps=False,
        gui_callback=received.append,
        require_translation=True,
    )
    failed = _task(1)
    successful = _task(2)
    successful.translation = "譯文"
    input_queue = queue.SimpleQueue()
    input_queue.put(failed)
    input_queue.put(successful)
    input_queue.put(None)

    exporter.loop(input_queue)

    assert [task.segment_id for task in received] == [1, 2]
    subtitles = (tmp_path / "captions.srt").read_text(encoding="utf-8")
    assert "1\n00:00:00,000 --> 00:00:01,000\nsource-1\n\n" in subtitles
    assert "2\n00:00:00,000 --> 00:00:01,000\nsource-2\n譯文\n\n" in subtitles


def test_subtitle_event_includes_latency_breakdown():
    exporter = ResultExporter(
        cqhttp_url=None,
        cqhttp_token=None,
        discord_webhook_url=None,
        telegram_token=None,
        telegram_chat_id=None,
        output_file_path=None,
        proxy=None,
        output_whisper_result=True,
        output_timestamps=False,
    )
    exporter.subtitle_share_queue = queue.SimpleQueue()
    task = _task(3)
    task.translation = "譯文"
    task.asr_latency_ms = 420.25
    task.translation_queue_latency_ms = 35.4
    task.llm_latency_ms = 1210.8
    task.total_latency_ms = 2080.1
    input_queue = queue.SimpleQueue()
    input_queue.put(task)
    input_queue.put(None)

    exporter.loop(input_queue)

    event = exporter.subtitle_share_queue.get()
    assert event["event"] == "subtitle"
    assert event["data"]["asr_latency_ms"] == 420.2
    assert event["data"]["translation_queue_latency_ms"] == 35.4
    assert event["data"]["llm_latency_ms"] == 1210.8
    assert event["data"]["total_latency_ms"] == 2080.1


def test_machine_readable_subtitle_event_includes_latency(capsys):
    exporter = ResultExporter(
        cqhttp_url=None,
        cqhttp_token=None,
        discord_webhook_url=None,
        telegram_token=None,
        telegram_chat_id=None,
        output_file_path=None,
        proxy=None,
        output_whisper_result=True,
        output_timestamps=False,
        emit_json_events=True,
    )
    task = _task(4)
    task.translation = "譯文"
    task.total_latency_ms = 987.6
    input_queue = queue.SimpleQueue()
    input_queue.put(task)
    input_queue.put(None)

    exporter.loop(input_queue)

    marker_line = next(
        line for line in capsys.readouterr().out.splitlines()
        if line.startswith("__ST_SUBTITLE_EVENT__")
    )
    payload = json.loads(marker_line.removeprefix("__ST_SUBTITLE_EVENT__"))
    assert payload["segment_id"] == 4
    assert payload["translated"] == "譯文"
    assert payload["total_latency_ms"] == 987.6


def test_overlap_deduplication_is_conservative_for_cjk_and_latin():
    assert remove_text_overlap(
        "今日は新しいゲームを",
        "新しいゲームを始めます",
    ) == "始めます"
    assert remove_text_overlap(
        "We are testing the new game",
        "the new game today",
    ) == "today"
    assert remove_text_overlap("今日は雨", "今日は晴れ") == "今日は晴れ"


def test_discarded_overlap_never_prints_an_untranslated_subtitle(capsys):
    segmenter = SubtitleSegmenter(
        print_result=True,
        output_timestamps=True,
    )
    first = _task(1)
    first.transcript = "あのランプの色、ランプの色、何かな？ランプの色。"
    first.time_range = (0.0, 6.0)
    duplicate = _task(2)
    duplicate.transcript = "ランプの色、ランプの色、何かな？ランプの色。"
    duplicate.time_range = (6.0, 9.0)
    duplicate.audio_overlap_ms = 100
    input_queue = queue.SimpleQueue()
    output_queue = queue.SimpleQueue()
    for task in (first, duplicate, None):
        input_queue.put(task)

    segmenter.loop(input_queue, output_queue)

    assert output_queue.get() is first
    assert output_queue.get() is None
    assert capsys.readouterr().out.splitlines() == [
        "00:00:00,000 --> 00:00:06,000 あのランプの色、ランプの色、何かな？ランプの色。"
    ]


def test_punctuation_only_asr_fragment_never_reaches_translation(capsys):
    segmenter = SubtitleSegmenter(print_result=True, output_timestamps=True)
    punctuation = _task(1)
    punctuation.transcript = "。"
    following = _task(2)
    following.transcript = "新たな未来"
    input_queue = queue.SimpleQueue()
    output_queue = queue.SimpleQueue()
    for task in (punctuation, following, None):
        input_queue.put(task)

    segmenter.loop(input_queue, output_queue)

    assert output_queue.get() is following
    assert output_queue.get() is None
    assert " 。" not in capsys.readouterr().out


def test_subtitle_assembler_merges_adjacent_incomplete_segments():
    segmenter = SubtitleSegmenter(
        deduplicate_overlap=False,
        assembler_enabled=True,
        assembler_wait_ms=100,
        assembler_max_duration=6.0,
        assembler_gap_threshold=0.8,
    )
    first = _task(1)
    first.transcript = "もし明日雨なら"
    first.raw_transcript = first.transcript
    first.time_range = (0.0, 2.0)
    second = _task(2)
    second.transcript = "室内に変更します。"
    second.raw_transcript = second.transcript
    second.time_range = (2.1, 4.0)
    input_queue = queue.SimpleQueue()
    output_queue = queue.SimpleQueue()
    input_queue.put(first)
    input_queue.put(second)
    input_queue.put(None)

    segmenter.loop(input_queue, output_queue)
    merged = output_queue.get()

    assert merged.segment_id == 1
    assert merged.transcript == "もし明日雨なら室内に変更します。"
    assert merged.time_range == (0.0, 4.0)
    assert output_queue.get() is None


def test_cjk_boundary_re_emission_is_trimmed_within_time_window():
    for start in (1.0, 2.5):
        segmenter = SubtitleSegmenter(assembler_enabled=False)
        first = _task(1)
        first.transcript = "今日は新しいゲームを"
        first.time_range = (0.0, 1.0)
        second = _task(2)
        second.transcript = "新しいゲームを始めます"
        second.time_range = (start, start + 1.0)
        second.audio_overlap_ms = 100

        assert segmenter._prepare(first) is first
        assert segmenter._prepare(second) is second
        assert second.transcript == "始めます"


def test_cjk_repeated_prefix_after_time_window_is_kept():
    for start in (2.51, 6.0):
        segmenter = SubtitleSegmenter(assembler_enabled=False)
        first = _task(1)
        first.transcript = "今日は新しいゲームを"
        first.time_range = (0.0, 1.0)
        second = _task(2)
        second.transcript = "新しいゲームを始めます"
        second.time_range = (start, start + 1.0)
        second.audio_overlap_ms = 100

        assert segmenter._prepare(first) is first
        assert segmenter._prepare(second) is second
        assert second.transcript == "新しいゲームを始めます"


def test_fully_overlapping_cjk_segment_seconds_later_is_emitted():
    segmenter = SubtitleSegmenter(assembler_enabled=False)
    first = _task(1)
    first.transcript = "みんな頑張れ"
    first.time_range = (0.0, 1.0)
    repeated = _task(2)
    repeated.transcript = first.transcript
    repeated.time_range = (6.0, 7.0)
    repeated.audio_overlap_ms = 100
    incoming = queue.SimpleQueue()
    outgoing = queue.SimpleQueue()
    for task in (first, repeated, None):
        incoming.put(task)

    segmenter.loop(incoming, outgoing)

    assert outgoing.get() is first
    assert outgoing.get() is repeated
    assert repeated.transcript == "みんな頑張れ"
    assert outgoing.get() is None


def test_cjk_overlap_inside_previous_segment_is_kept():
    segmenter = SubtitleSegmenter(assembler_enabled=False)
    first = _task(1)
    first.transcript = "新しいゲームを今日は始めます"
    second = _task(2)
    second.transcript = "新しいゲームを始めます"
    second.time_range = (1.0, 2.0)
    second.audio_overlap_ms = 100

    assert segmenter._prepare(first) is first
    assert segmenter._prepare(second) is second
    assert second.transcript == "新しいゲームを始めます"


def test_fixed_term_normalization_shadow_preserves_raw_rejection():
    from stream_translator_gpt.translation_policy import validate_translation

    request = TranslationRequest(segment_id=1, source_text="Alice is here",
                                 glossary={"Alice": "ALICE"}, target_language="English")
    output = "Ａlice is here now"
    baseline = validate_translation(request, output)
    events = []

    assert validate_translation(request, output, shadow_events=events) == baseline
    assert "fixed_term_missing" in [issue.code for issue in baseline]
    assert events == [{"event": "fixed_term_normalization_mismatch", "term": "ALICE"}]
    events.clear()
    validate_translation(request, "ALICE is here now", shadow_events=events)
    validate_translation(request, "Bob is here now", shadow_events=events)
    assert events == []


def test_attempt_logs_length_and_long_repetition_without_changing_output(
        monkeypatch, tmp_path, capsys):
    normal_output = "abcdefg" * 2
    repeated_output = "abcdefg" * 3
    responses = iter([(repeated_output, "length"), (normal_output, "stop")])

    def create(**kwargs):
        content, reason = next(responses)
        choice = SimpleNamespace(message=SimpleNamespace(content=content), finish_reason=reason)
        return SimpleNamespace(choices=[choice])

    fake_client = SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create=create)))
    monkeypatch.setattr("openai.OpenAI", lambda **kwargs: fake_client)
    monkeypatch.setattr("httpx.Client", lambda **kwargs: None)
    monkeypatch.setenv("STREAM_TRANSLATOR_REQUEST_LOG", "1")
    monkeypatch.setenv("STREAM_TRANSLATOR_LOG_DIR", str(tmp_path))
    client = LLMClient("GPT", "custom", "Translate", 0, None, False,
                       provider="openai_compatible", api_key="test-key", output_format="text")
    task = _task(1)

    client.translate(task)
    assert task.translation == repeated_output
    assert not task.translation_failed
    client.translate(task)
    assert task.translation == normal_output
    client.close()

    log = (tmp_path / "translation_requests.jsonl").read_text(encoding="utf-8")
    first, second = map(json.loads, log.splitlines())
    assert first["shadow_events"] == [
        {"event": "finish_reason_length", "source_length": 8, "output_length": 21, "ratio": 21 / 8},
        {"event": "long_repetition_shadow"},
    ]
    assert "shadow_events" not in second
    assert first["validation"] == []
    assert "test-key" not in log and repeated_output not in log
    captured = capsys.readouterr()
    assert "Translation shadow diagnostics" not in captured.out
    assert captured.err.splitlines() == [_shadow_summary(length=1, repetition=1)]


def test_llm_client_reuses_and_closes_gemini_client(monkeypatch):
    from google import genai

    created = []
    closed = []

    def make_client(**kwargs):
        created.append(kwargs)
        return SimpleNamespace(
            models=SimpleNamespace(generate_content=lambda **kwargs: SimpleNamespace(
                text="Hello",
                candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="MAX_TOKENS"))],
            )),
            close=lambda: closed.append(True),
        )

    monkeypatch.setattr(genai, "Client", make_client)
    monkeypatch.setattr("stream_translator_gpt.llm_translator.ApiKeyPool.use_google_api", lambda: None)
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    client = LLMClient("Gemini", "gemini-2.5-flash", "Translate", 0, None, False,
                       gemini_base_url="https://example.test", output_format="text")

    for segment_id, api_key in enumerate(("test-key", "test-key", "", ""), start=1):
        monkeypatch.setenv("GOOGLE_API_KEY", api_key)
        task = _task(segment_id)
        client.translate(task)
        assert task.translation == "Hello"
        assert not task.translation_failed
        assert task._attempt_finish_reason == "MAX_TOKENS"
        assert task._attempt_shadow_events == [
            {"event": "finish_reason_length", "source_length": 8, "output_length": 5, "ratio": 5 / 8},
        ]

    http_options = {"base_url": "https://example.test", "timeout": 30000}
    assert created == [{"api_key": "test-key", "http_options": http_options},
                       {"api_key": "", "http_options": http_options}]
    client.close()
    assert closed == [True, True]
    assert not client._gemini_clients


def _shadow_summary(length=0, repetition=0):
    return ("[INFO] Translation shadow diagnostics fixed_term_normalization_mismatch=0 "
            f"finish_reason_length={length} long_repetition_shadow={repetition}")


def test_shadow_summary_is_cumulative_and_precedes_end_of_stream(monkeypatch, capsys):
    client = LLMClient("GPT", "custom", "Translate", 0, None, False,
                       provider="openai_compatible", api_key="test-key", output_format="text")

    def translate(client, task):
        task.translation = "Hello"
        task._attempt_shadow_events.append({"event": "finish_reason_length"})

    closed = []
    close = client.close

    def record_close():
        closed.append(True)
        close()

    monkeypatch.setattr(client, "provider_adapter", SimpleNamespace(translate=translate))
    monkeypatch.setattr(client, "close", record_close)
    monkeypatch.setattr("stream_translator_gpt.llm_translator.request_log.log_attempt", lambda *args: None)

    for segment_id in range(1, 402):
        client.translate(_task(segment_id))
    captured = capsys.readouterr()
    assert "Translation shadow diagnostics" not in captured.out
    assert captured.err.splitlines() == [_shadow_summary(length=200), _shadow_summary(length=400)]

    class OutputQueue(queue.SimpleQueue):
        def put(self, task):
            if task is None:
                captured = capsys.readouterr()
                assert "Translation shadow diagnostics" not in captured.out
                assert captured.err.splitlines() == [_shadow_summary(length=401)]
            super().put(task)

    incoming = queue.SimpleQueue()
    outgoing = OutputQueue()
    incoming.put(None)
    ParallelTranslator(client, timeout=0, retry_if_translation_fails=False).loop(incoming, outgoing)
    assert outgoing.get_nowait() is None
    assert closed == [True]


def test_long_repetition_ignores_units_without_letters():
    from stream_translator_gpt.translation_policy import has_long_repetition

    assert not has_long_repetition("♪" * 24)
    assert not has_long_repetition("─" * 30)
    assert not has_long_repetition("0123 !_" * 4)
    assert has_long_repetition("─" * 30 + "abcdefg" * 3)


def test_fixed_term_shadow_preserves_short_circuit_with_malformed_target(monkeypatch):
    from stream_translator_gpt import translation_policy

    # Inject the malformed match here because earlier validation uses str.replace.
    monkeypatch.setattr(translation_policy, "_matching_glossary",
                        lambda *args: {"Alice": "ALICE", "Bob": ["BOB"]})
    request = TranslationRequest(segment_id=1, source_text="Alice met Bob",
                                 glossary={"Alice": "ALICE", "Bob": "BOB"},
                                 target_language="English")
    validate_translation = translation_policy.validate_translation
    output = "Ａlice is here now"
    baseline = validate_translation(request, output)
    events = []

    assert validate_translation(request, output, shadow_events=events) == baseline
    assert "fixed_term_missing" in [issue.code for issue in baseline]
    assert events == [{"event": "fixed_term_normalization_mismatch", "term": "ALICE"}]
