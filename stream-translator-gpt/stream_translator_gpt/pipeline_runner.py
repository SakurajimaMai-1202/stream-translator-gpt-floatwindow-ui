import os
import queue
import sys
import threading
import time

from .startup import configure_logging, report_startup
from .audio_getter import StreamAudioGetter, LocalFileAudioGetter, DeviceAudioGetter
from .process_audio_capture import ProcessAudioGetter
from .audio_slicer import AudioSlicer
from .audio_preprocessor import build_audio_preprocessor
from .common import AudioSourceQueue, ApiKeyPool, FRAME_DURATION, INFO, is_url, ObservableTaskQueue, PipelineWorkers, create_pipeline_backlog_monitors, configure_utf8_stdio
from .audio_ring_buffer import StartupAudioRingBuffer
from .common import AUDIO_STREAM_GAP, emit_subtitle_event
from .provisional_translator import ProvisionalTranslatorController
from .result_exporter import ResultExporter
from .ja_punctuator import JA_PUNCT_ENV_VAR, JapanesePunctuator, resolve_ja_punct_model_dir, should_preload_ja_punct
from .subtitle_segmenter import SubtitleSegmenter, model_emits_punctuation


PIPELINE_DEFAULTS = {
    "format": "ba/wa*", "min_audio_length": 0.7, "max_audio_length": 6.0,
    "target_audio_length": 3.0, "continuous_no_speech_threshold": 0.5,
    "prefix_retention_length": 0.25, "vad_threshold": 0.35, "vad_backend": "firered",
    "slicing_mode": "omnivad_native", "gemini_model": "gemini-2.5-flash-lite",
    "gpt_model": "gpt-5-nano", "translation_model_family": "auto", "use_json_result": False,
}


class StartupBufferedAudioQueue:
    def __init__(self, target, mode):
        self._target = target
        self._ring = StartupAudioRingBuffer(mode=mode, gap_sentinel=AUDIO_STREAM_GAP)
        self._lock = threading.Lock()
        self._buffering = True
        self._cancelled = False

    def __getattr__(self, name):
        return getattr(self._target, name)

    def put(self, item, block=True, timeout=None, *, timeline_advance=0.0):
        with self._lock:
            if self._cancelled:
                return
            if self._buffering:
                if item is not None:
                    self._ring.push(item)
                    return
                self._flush_locked()
            return self._target.put(item, block=block, timeout=timeout, timeline_advance=timeline_advance)

    def _flush_locked(self):
        if self._buffering and not self._cancelled:
            self._ring.drain_to_queue(self._target)
            self._buffering = False

    def flush_and_passthrough(self):
        with self._lock:
            self._flush_locked()

    def cancel(self):
        with self._lock:
            self._cancelled = True
            self._ring.cancel()


def create_provisional_controller(options, translator, emit_fn, *, primary_queue=None):
    mode = str(options.get("provisional_translation_mode") or "off").strip().lower()
    if not options.get("emit_json_events") or mode not in ("original_preview", "provisional_translate"):
        return None
    translate_fn = None
    if mode == "provisional_translate":
        if translator is None:
            return None

        def translate_fn(text):
            result = translator.llm_client.translate_preview(text)
            return str((result or {}).get("translation") or "").strip()

    def is_primary_busy():
        return bool(getattr(translator, "_in_flight", None)) or (
            primary_queue is not None and not primary_queue.empty())

    def emit(event):
        emit_fn({**event.to_payload(), "timestamp": f"provisional:{event.segment_id}"})

    return ProvisionalTranslatorController(mode=mode, translate_fn=translate_fn,
                                           is_primary_busy=is_primary_busy, emit_fn=emit,
                                           emit_original_immediately=True)


class PipelineController:

    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self._lock = threading.Lock()
        self.audio_getter = None

    def set_audio_getter(self, audio_getter) -> None:
        with self._lock:
            self.audio_getter = audio_getter
            if self.stop_event.is_set() and hasattr(audio_getter, "stop"):
                audio_getter.stop()

    def request_stop(self) -> None:
        self.stop_event.set()
        with self._lock:
            audio_getter = self.audio_getter
        if audio_getter is not None and hasattr(audio_getter, "stop"):
            audio_getter.stop()


def create_audio_getter(url: str, options: dict):
    if url.lower() == 'process_audio':
        if options.get('loopback'):
            raise ValueError('指定應用程式音訊不可與系統音訊同時啟用。')
        return ProcessAudioGetter(options.get('process_id'), options.get('process_start_time'))
    if options.get("loopback") or url.lower() == "loopback":
        return DeviceAudioGetter(
            device_index=options.get("device_index"),
            recording_interval=options.get("device_recording_interval", 0.1),
            use_loopback=True,
        )
    if url.lower() == "device":
        return DeviceAudioGetter(
            device_index=options.get("device_index"),
            recording_interval=options.get("device_recording_interval", 0.1),
            use_loopback=False,
        )
    throttle = options.get("realtime_processing", False)
    if is_url(url):
        return StreamAudioGetter(
            realtime_throttle=throttle,
            url=url,
            format=options.get("format"),
            cookies=options.get("cookies"),
            proxy=options.get("input_proxy"),
        )
    return LocalFileAudioGetter(file_path=url, realtime_throttle=throttle)


def native_short_segment_target(use_qwen3_asr: bool, language: str | None) -> float:
    return 1.5 if use_qwen3_asr and (language or '').strip().lower() in {'ja', 'japanese'} else 0.0


def create_slicer(options: dict):
    return AudioSlicer(
        min_audio_length=options.get("min_audio_length"),
        max_audio_length=options.get("max_audio_length"),
        target_audio_length=options.get("target_audio_length"),
        continuous_no_speech_threshold=options.get("continuous_no_speech_threshold"),
        dynamic_no_speech_threshold=not bool(options.get("disable_dynamic_no_speech_threshold")),
        prefix_retention_length=options.get("prefix_retention_length"),
        vad_threshold=options.get("vad_threshold"),
        dynamic_vad_threshold=not bool(options.get("disable_dynamic_vad_threshold")),
        vad_backend=options.get("vad_backend"),
        firered_vad_model_path=options.get("firered_vad_model_path"),
        disable_vad=bool(options.get("disable_vad")),
        vad_every_n_frames=options.get("vad_every_n_frames", 1),
        slicing_mode=options.get("slicing_mode", "omnivad_native"),
        omnivad_smooth_window_size=options.get("omnivad_smooth_window_size", 5),
        omnivad_pad_start_frame=options.get("omnivad_pad_start_frame", 5),
        omnivad_min_speech_frame=options.get("omnivad_min_speech_frame", 8),
        omnivad_max_speech_frame=options.get("omnivad_max_speech_frame", 2000),
        omnivad_min_silence_frame=options.get("omnivad_min_silence_frame", 20),
        omnivad_threshold=options.get("omnivad_threshold", 0.35),
        omnivad_adaptive_cut_enabled=options.get("omnivad_adaptive_cut_enabled", False),
        omnivad_adaptive_cut_max_audio_length=options.get("omnivad_adaptive_cut_max_audio_length", 14),
        omnivad_adaptive_cut_depth_db=options.get("omnivad_adaptive_cut_depth_db", 12),
        native_short_segment_target=native_short_segment_target(options.get('use_qwen3_asr'), options.get('language')),
        preprocessor=build_audio_preprocessor(
            enabled=bool(options.get("audio_preprocess")),
            agc_enabled=not bool(options.get("disable_audio_agc")),
            agc_max_gain_db=options.get("audio_agc_max_gain_db", 30.0),
            highpass_enabled=bool(options.get("audio_highpass")),
        ),
    )


def create_translator(options: dict):
    if not options.get("translation_prompt"):
        return None
    import json as _json
    glossary = {}
    translation_glossary = options.get("translation_glossary")
    if translation_glossary:
        try:
            glossary = _json.loads(translation_glossary)
            if not isinstance(glossary, dict):
                glossary = {}
        except (ValueError, TypeError):
            pass

    from .llm_translator import LLMClient, ParallelTranslator
    from .translation_policy import get_capabilities, resolve_model_family
    provider = options.get("translation_provider")
    if not provider or provider == "auto":
        provider = (
            "gemini" if options.get("google_api_key") else
            "openai_compatible" if options.get("gpt_base_url") or options.get("openai_base_url") else "openai"
        )
    model = options.get("gemini_model") if provider == "gemini" else options.get("gpt_model")
    model_family = resolve_model_family(
        options.get("translation_model_family"),
        model,
        provider,
    )
    capabilities = get_capabilities(model_family)
    optimizer_active = bool(options.get("hy_mt2_optimizer_enabled")) and model_family == "hy_mt2"
    history_size = int(options.get("translation_history_size", 0))
    index_active = bool(options.get("index_translate_optimizer_enabled")) and model_family == "index_translate"
    if optimizer_active or index_active:
        context_key = "hy_mt2_context_window" if optimizer_active else "index_translate_context_window"
        history_size = max(history_size, max(0, min(5, int(options.get(context_key, 3)))))
    requested_concurrency = int(options.get("translation_max_concurrency") or 0)
    max_concurrency = requested_concurrency or capabilities.default_max_concurrency

    if provider == "gemini":
        llm_client = LLMClient(
            llm_type=LLMClient.LLM_TYPE.GEMINI,
            model=options.get("gemini_model"),
            prompt=options.get("translation_prompt"),
            translation_target_language=options.get("translation_target_language"),
            history_size=history_size,
            proxy=options.get("processing_proxy"),
            use_json_result=options.get("use_json_result"),
            gemini_base_url=options.get("gemini_base_url"),
            glossary=glossary,
            model_family=model_family,
            output_format=options.get("translation_output_format", "auto"),
            max_output_tokens=options.get("translation_max_output_tokens", 128),
            provider=provider,
            glossary_audit_enabled=options.get("translation_glossary_audit_enabled", False),
            contextual_disambiguation=bool(options.get("contextual_disambiguation", False)),
            hy_mt2_native_mt3=options.get("hy_mt2_native_mt3", False),
            hy_mt2_optimizer_enabled=optimizer_active,
            hy_mt2_context_window=options.get("hy_mt2_context_window", 3),
            hy_mt2_max_context_chars=options.get("hy_mt2_max_context_chars", 1000),
            hy_mt2_max_terms=options.get("hy_mt2_max_terms", 10),
            hy_mt2_style=options.get("hy_mt2_style", True),
            hy_mt2_style_text=options.get("hy_mt2_style_text", ""),
            hy_mt2_preferences=options.get("hy_mt2_preferences", ""),
            hy_mt2_debug=options.get("hy_mt2_debug", False),
            hy_mt2_aliases=options.get("hy_mt2_aliases"),
            hy_mt2_glossary_folder=options.get("hy_mt2_glossary_folder"),
            index_translate_optimizer_enabled=bool(options.get("index_translate_optimizer_enabled")),
            index_translate_context_window=options.get("index_translate_context_window", 3),
            index_translate_max_context_chars=options.get("index_translate_max_context_chars", 1000),
            index_translate_max_terms=options.get("index_translate_max_terms", 10),
            index_translate_style=options.get("index_translate_style", True),
            index_translate_style_text=options.get("index_translate_style_text", ""),
            index_translate_preferences=options.get("index_translate_preferences", ""),
            index_translate_debug=options.get("index_translate_debug", False),
            index_translate_aliases=options.get("index_translate_aliases"),
            index_translate_glossary_folder=options.get("index_translate_glossary_folder"),
        )
    else:
        llm_client = LLMClient(
            llm_type=LLMClient.LLM_TYPE.GPT,
            api_key=options.get("openai_api_key"),
            base_url=options.get("gpt_base_url") or options.get("openai_base_url"),
            request_timeout=max(1.0, float(options.get("translation_timeout") or 30)),
            model=options.get("gpt_model"),
            prompt=options.get("translation_prompt"),
            translation_target_language=options.get("translation_target_language"),
            history_size=history_size,
            proxy=options.get("processing_proxy"),
            use_json_result=options.get("use_json_result"),
            glossary=glossary,
            model_family=model_family,
            output_format=options.get("translation_output_format", "auto"),
            max_output_tokens=options.get("translation_max_output_tokens", 128),
            provider=provider,
            glossary_audit_enabled=options.get("translation_glossary_audit_enabled", False),
            contextual_disambiguation=bool(options.get("contextual_disambiguation", False)),
            hy_mt2_native_mt3=options.get("hy_mt2_native_mt3", False),
            hy_mt2_optimizer_enabled=optimizer_active,
            hy_mt2_context_window=options.get("hy_mt2_context_window", 3),
            hy_mt2_max_context_chars=options.get("hy_mt2_max_context_chars", 1000),
            hy_mt2_max_terms=options.get("hy_mt2_max_terms", 10),
            hy_mt2_style=options.get("hy_mt2_style", True),
            hy_mt2_style_text=options.get("hy_mt2_style_text", ""),
            hy_mt2_preferences=options.get("hy_mt2_preferences", ""),
            hy_mt2_debug=options.get("hy_mt2_debug", False),
            hy_mt2_aliases=options.get("hy_mt2_aliases"),
            hy_mt2_glossary_folder=options.get("hy_mt2_glossary_folder"),
            index_translate_optimizer_enabled=bool(options.get("index_translate_optimizer_enabled")),
            index_translate_context_window=options.get("index_translate_context_window", 3),
            index_translate_max_context_chars=options.get("index_translate_max_context_chars", 1000),
            index_translate_max_terms=options.get("index_translate_max_terms", 10),
            index_translate_style=options.get("index_translate_style", True),
            index_translate_style_text=options.get("index_translate_style_text", ""),
            index_translate_preferences=options.get("index_translate_preferences", ""),
            index_translate_debug=options.get("index_translate_debug", False),
            index_translate_aliases=options.get("index_translate_aliases"),
            index_translate_glossary_folder=options.get("index_translate_glossary_folder"),
        )

    return ParallelTranslator(
        llm_client=llm_client,
        timeout=options.get("translation_timeout", 10),
        retry_if_translation_fails=options.get("retry_if_translation_fails", True),
        max_concurrency=max_concurrency,
        backlog_limit=options.get("translation_backlog_limit", 8),
        backlog_max_age=options.get("translation_backlog_max_age", 20),
        breaker_threshold=options.get("translation_breaker_threshold", 3),
    )


def create_exporter(options: dict, subtitle_share_push_url: str | None, subtitle_share_token: str | None):
    return ResultExporter(
        cqhttp_url=options.get("cqhttp_url"),
        cqhttp_token=options.get("cqhttp_token"),
        discord_webhook_url=options.get("discord_webhook_url"),
        telegram_token=options.get("telegram_token"),
        telegram_chat_id=options.get("telegram_chat_id"),
        output_file_path=options.get("output_file_path"),
        proxy=options.get("output_proxy"),
        output_whisper_result=not bool(options.get("hide_transcribe_result")),
        output_timestamps=bool(options.get("output_timestamps")),
        show_latency_log=bool(options.get("show_latency_log")),
        emit_json_events=bool(options.get("emit_json_events")),
        require_translation=bool(
            options.get("translation_prompt")
            and not options.get("disable_paired_subtitle_mode", False)
        ),
        subtitle_share_push_url=subtitle_share_push_url,
        subtitle_share_token=subtitle_share_token,
    )


def create_subtitle_segmenter(options: dict, *, segmenter_cls=None):
    model_id = options.get("model")
    for backend in ("nemo_asr", "sensevoice_asr", "qwen3_asr"):
        if options.get(f"use_{backend}"):
            key = "sensevoice_model" if backend == "sensevoice_asr" else f"{backend}_model"
            model_id = options.get(key)
            break
    override = options.get("asr_emits_punctuation")
    emits = model_emits_punctuation(model_id) if override is None else bool(override)
    if options.get("asr_no_punctuation"):
        emits = False
    punctuator = None
    if not emits and bool(options.get("ja_punct_enabled", False)):
        requested_dir = options.get("ja_punct_model_dir") or os.environ.get(JA_PUNCT_ENV_VAR)
        directory = resolve_ja_punct_model_dir(requested_dir)
        if directory is not None:
            punctuator = JapanesePunctuator(model_dir=directory)
            if should_preload_ja_punct():
                punctuator.start_preload()
        elif requested_dir:
            print(f"[WARNING] Japanese punctuation model directory {requested_dir!s} is missing required files.",
                  file=sys.stderr)
    native_vad = not options.get("disable_vad") and options.get("slicing_mode", "omnivad_native") == "omnivad_native"
    source = options.get("url", "").lower()
    chunk = None
    if options.get("loopback") or source in ("device", "loopback"):
        chunk = options.get("device_recording_interval", 0.1)
    elif source == "process_audio":
        # NativeCapture.read returns up to 100 ms (48 kHz stereo buffer of 9600 floats).
        chunk = 0.1
    elif options.get("realtime_processing"):
        # Throttled readers deliver 512 samples per chunk.
        chunk = FRAME_DURATION
    bound_ms = 0
    if native_vad and chunk is not None:
        # End silence is already part of the minimum buffered duration.
        new_ms = options.get("min_audio_length", 0.7) * 1000 - options.get("prefix_retention_length", 0.25) * 1000
        vad_ms = (options.get("omnivad_min_speech_frame", 8) + options.get("omnivad_min_silence_frame", 20)) * 10
        # A capture chunk and a slicer frame may already be in progress.
        bound_ms = max(new_ms, vad_ms) - chunk * 1000 - FRAME_DURATION * 1000
    segmenter = (segmenter_cls or SubtitleSegmenter)(
        emits_punctuation=emits,
        filler_guard_enabled=not emits and not options.get("disable_ja_filler_guard", False),
        punctuator=punctuator,
        deduplicate_overlap=not options.get("disable_asr_overlap_deduplication", False),
        assembler_enabled=not options.get("disable_subtitle_assembler", False),
        assembler_wait_ms=options.get("subtitle_assembler_wait_ms", 400),
        assembler_max_duration=options.get("subtitle_assembler_max_duration", 6.0),
        assembler_gap_threshold=options.get("subtitle_assembler_gap_threshold", 0.8),
        print_result=not bool(options.get("hide_transcribe_result")),
        output_timestamps=bool(options.get("output_timestamps")),
    )
    if hasattr(segmenter, "assembler_skip_idle_wait"):
        segmenter.assembler_skip_idle_wait = bound_ms > 0 and not options.get("disable_subtitle_assembler_skip_idle_wait", False)
    if hasattr(segmenter, "min_next_audio_ms"):
        segmenter.min_next_audio_ms = bound_ms
    return segmenter


def run_inprocess_pipeline(url: str,
                           options: dict,
                           transcriber,
                           controller: PipelineController | None = None,
                           subtitle_share_push_url: str | None = None,
                           subtitle_share_token: str | None = None,
                           *, load_asr=None, on_start=None) -> int:
    configure_utf8_stdio()
    configure_logging()
    options = {**PIPELINE_DEFAULTS, **options}
    if options.get("proxy"):
        for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
            os.environ[key] = options["proxy"]
    options["gpt_base_url"] = options.get("gpt_base_url") or options.get("openai_base_url")
    options["gemini_base_url"] = options.get("google_base_url") or options.get("gemini_base_url")
    if options["gpt_base_url"]:
        os.environ["OPENAI_BASE_URL"] = options["gpt_base_url"]
    ApiKeyPool.init(openai_api_key=options.get("openai_api_key"), google_api_key=options.get("google_api_key"))

    timings = {"model": options.get("_model_load_ms")}

    def timed(name, factory, *args):
        start = time.perf_counter()
        result = factory(*args)
        timings[name] = (time.perf_counter() - start) * 1000
        return result

    buffer_mode = str(options.get("startup_audio_buffer_mode") or "off").strip().lower()
    early_capture = (
        buffer_mode in ("low_latency", "full_capture") and transcriber is None
        and load_asr is not None and (options.get("loopback") or
        url.lower() in ("process_audio", "device", "loopback") or is_url(url))
    )
    audio_getter = buffered_queue = provisional = translator = None
    queues = ()

    def open_source():
        source = timed("source", create_audio_getter, url, options)
        if controller is not None:
            controller.set_audio_getter(source)
        return source

    try:
        if early_capture:
            getter_to_slicer_queue = AudioSourceQueue()
            buffered_queue = StartupBufferedAudioQueue(getter_to_slicer_queue, buffer_mode)
            audio_getter = open_source()
            workers = PipelineWorkers()
            workers.start(audio_getter.loop, output_queue=buffered_queue)

        if transcriber is None:
            if load_asr is None:
                raise ValueError("A transcriber or ASR loader is required")
            transcriber = timed("model", load_asr, options)

        if buffered_queue is None:
            getter_to_slicer_queue = AudioSourceQueue()
        slicer_to_transcriber_queue = ObservableTaskQueue(audio_source=getter_to_slicer_queue)
        transcriber_to_segmenter_queue = queue.SimpleQueue()
        segmenter_to_translator_queue = queue.SimpleQueue()
        translator_to_exporter_queue = queue.SimpleQueue() if options.get("translation_prompt") else segmenter_to_translator_queue

        backlog_monitors = create_pipeline_backlog_monitors(
            getter_to_slicer_queue, slicer_to_transcriber_queue,
            transcriber_to_segmenter_queue, segmenter_to_translator_queue,
            translator_to_exporter_queue)

        slicer = timed("slicer", create_slicer, options)
        translator = timed("translator", create_translator, options)
        # Each invocation owns one source/session; reset before any worker starts.
        if translator is not None:
            translator.llm_client.reset_context()
        segmenter = create_subtitle_segmenter(dict(options, url=url))
        if hasattr(segmenter, "activity"):
            segmenter.activity = slicer_to_transcriber_queue
        # The segmenter decides which ASR results actually enter translation.
        # Printing earlier leaves untranslated rows behind for discarded overlaps.
        transcriber.print_result = False
        exporter = create_exporter(options, subtitle_share_push_url, subtitle_share_token)

        if buffered_queue is None:
            audio_getter = open_source()
            workers = PipelineWorkers()
        queues = (getter_to_slicer_queue, slicer_to_transcriber_queue,
                  transcriber_to_segmenter_queue, segmenter_to_translator_queue,
                  translator_to_exporter_queue)
        provisional = create_provisional_controller(
            options, translator, emit_subtitle_event, primary_queue=segmenter_to_translator_queue)
        if provisional is not None:
            segmenter.on_provisional_candidate = provisional.submit
            exporter.on_segment_finalized = provisional.mark_finalized
            provisional.start()
        report_startup(options, transcriber, slicer, segmenter, translator, exporter, timings)
        if buffered_queue is None:
            workers.start(audio_getter.loop, output_queue=getter_to_slicer_queue)
        workers.start(slicer.loop, input_queue=getter_to_slicer_queue, output_queue=slicer_to_transcriber_queue)
        workers.start(transcriber.loop,
                            input_queue=slicer_to_transcriber_queue,
                            output_queue=transcriber_to_segmenter_queue)
        workers.start(segmenter.loop,
                            input_queue=transcriber_to_segmenter_queue,
                            output_queue=segmenter_to_translator_queue)
        if translator:
            workers.start(translator.loop,
                                input_queue=segmenter_to_translator_queue,
                                output_queue=translator_to_exporter_queue)
        exporter_thread = workers.start(exporter.loop, input_queue=translator_to_exporter_queue)

        if buffered_queue is not None:
            if controller is not None and controller.stop_event.is_set():
                buffered_queue.cancel()
                getter_to_slicer_queue.put(None)
            else:
                buffered_queue.flush_and_passthrough()
        print("__ST_ASR_READY__", flush=True)
        print(f"{INFO}Initialization complete, starting up...", flush=True)
        if on_start:
            on_start(audio_getter)
        while exporter_thread.is_alive():
            if controller is not None and controller.stop_event.is_set():
                if hasattr(audio_getter, "stop"):
                    audio_getter.stop()
            workers.raise_if_failed()
            for monitor in backlog_monitors:
                monitor.check()
            time.sleep(0.2)
        workers.raise_if_failed()
    finally:
        if buffered_queue is not None:
            buffered_queue.cancel()
        if provisional is not None:
            provisional.stop()
        if translator is not None and hasattr(translator, "llm_client"):
            collector = getattr(translator.llm_client, "_term_candidate_collector", None)
            if collector is not None:
                try:
                    collector.flush()
                except Exception:
                    pass
        if hasattr(audio_getter, "stop"):
            audio_getter.stop()
        for pending in queues:
            pending.put(None)
    print(f"{INFO}All processing completed, program exits.")
    return 0
