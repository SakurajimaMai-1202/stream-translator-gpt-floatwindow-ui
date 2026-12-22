import os
import re
import sys
import queue
import threading
import time

from collections import Counter, deque
from datetime import datetime, timezone
from copy import copy
from dataclasses import replace

from .common import TranslationTask, LoopWorkerBase, ApiKeyPool, INFO
from .translation_policy import (
    TranslationRequest,
    TranslationResult,
    create_prompt_strategy,
    get_capabilities,
    parse_translation_output,
    resolve_model_family,
    resolve_output_format,
    validate_translation,
    echoes_history,
    has_long_repetition,
    residual_kana_runs,
    residual_kana_share,
    localize_residual_kana,
    short_line_fallback,
    _matching_glossary,
)
from . import request_log
from .translation_glossary_auditor import TranslationGlossaryAuditor
from .qwen3_asr_postprocess import normalize_translation_script, is_traditional_chinese_target, strip_unknown_token
from .translation_output import TranslationOutputConversionError
from .translation_output import normalize_translation_output as _normalize_translation_output


def normalize_translation_output(text: str, target_language: str | None) -> str:
    # Resolve the converter here so tests can patch this module's normalize_translation_script.
    return _normalize_translation_output(text, target_language, converter=normalize_translation_script)


def _enqueue_time(task):
    if hasattr(task, "_queued_monotonic"):
        return task._queued_monotonic
    if task.translation_queued_at is None:
        task.translation_queued_at = task.latency_trace.translation_queued_at
    if task.translation_queued_at is None:
        task.translation_queued_at = time.perf_counter()
    task.latency_trace.translation_queued_at = task.translation_queued_at
    # Upstream traces use perf_counter, which may have a different epoch.
    age = time.perf_counter() - task.translation_queued_at
    task._queued_monotonic = time.monotonic() - max(0, age)
    return task._queued_monotonic


def _is_task_timeout(task: TranslationTask, timeout: float) -> bool:
    if hasattr(task, "_preview_deadline"):
        return time.perf_counter() >= task._preview_deadline
    return bool(timeout and time.monotonic() >= _enqueue_time(task) + timeout)


def _remaining(task, default):
    if hasattr(task, "_preview_deadline"):
        remaining = task._preview_deadline - time.perf_counter()
    elif getattr(task, "_translation_timeout", 0):
        remaining = _enqueue_time(task) + task._translation_timeout - time.monotonic()
    else:
        return default
    if remaining <= 0 or remaining < getattr(task, "_deadline_floor", 0):
        task._deadline_short = True
        raise TimeoutError("translation_deadline_expired")
    task._shortened_timeout = remaining < default
    return min(default, remaining)


def _causes(exc):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__


def _status(exc):
    for error in _causes(exc):
        status = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
        if isinstance(status, int):
            return status
    return None


def _is_timeout_error(exc):
    return any(isinstance(e, TimeoutError) or any(
        cls.__name__ in {"TimeoutException", "APITimeoutError"} for cls in type(e).__mro__)
        for e in _causes(exc))


def _classify_failure(task, exc):
    task._transport_failed = _transport_failure(exc)
    task._request_timed_out = not task._transport_failed and _is_timeout_error(exc)
    if task._request_timed_out and getattr(task, "_shortened_timeout", False):
        task._deadline_short = True


def _transport_failure(exc):
    status = _status(exc)
    if status is not None:
        return 500 <= status < 600
    causes = tuple(_causes(exc))
    if _is_timeout_error(exc):
        return False
    return any(isinstance(e, ConnectionError) or type(e).__name__ in {
        "ConnectError", "ReadError", "WriteError", "APIConnectionError"
    } for e in causes)


def _masked(message, key=None):
    for secret in (key, os.getenv("OPENAI_API_KEY"), os.getenv("GOOGLE_API_KEY")):
        if secret:
            message = message.replace(secret, "***")
    message = re.sub(r"(?i)(?:https?|socks[45]h?)://\S+|sk-[\w-]+|bearer\s+\S+", "***", message)
    message = re.sub(r"""(?ix)(?:api[-_ ]?key|token|password|secret|authorization)["']?\s*[:=]\s*["']?[^\s,'"}]+""",
                     "***", message)
    return " ".join(message.split())[:500]


def _log_failure(task, exc, key, level="ERROR", status=None):
    if level == "ERROR":
        provider = getattr(task, "_llm_type", "GPT")
        code = _status(exc) or status
        detail = f"HTTP {code}" if code and code >= 400 else type(exc).__name__
        print(f"[ERROR] {provider} 翻譯錯誤: {detail}", flush=True)
    chain = " <- ".join(f"{type(e).__name__}: {_masked(str(e), key)}" for e in _causes(exc))
    started = task._llm_latency_started_at
    elapsed = (time.perf_counter() - started) * 1000 if started is not None else 0
    print(f"[{level}] 翻譯請求失敗 attempt={max(1, task._translation_attempts)} "
          f"elapsed_ms={elapsed:.0f} status={_status(exc) or status} {chain}", file=sys.stderr, flush=True)


def _mark_timeout_latency(task: TranslationTask):
    started_at = task._llm_first_started_at if task._llm_first_started_at is not None else task._llm_latency_started_at
    finished_at = time.perf_counter()
    if task.llm_latency_ms is None and started_at is not None:
        task.llm_latency_ms = (finished_at - started_at) * 1000
    retry_started_at = getattr(task, "_llm_retry_started_at", None)
    if retry_started_at is not None:
        task.translation_retry_ms = (finished_at - retry_started_at) * 1000


class TranslationProvider:
    name = "unknown"

    def translate(self, client: "LLMClient", task: TranslationTask) -> None:
        raise NotImplementedError


class OpenAIProvider(TranslationProvider):
    name = "openai"

    def translate(self, client: "LLMClient", task: TranslationTask) -> None:
        client._translate_by_gpt(task)


class OpenAICompatibleProvider(OpenAIProvider):
    name = "openai_compatible"


class LMStudioProvider(OpenAICompatibleProvider):
    """LM Studio's OpenAI-compatible chat completions transport."""
    name = "lm_studio"


class LlamaCppProvider(OpenAICompatibleProvider):
    """llama-server's OpenAI-compatible chat completions transport."""
    name = "llama_cpp"


class GeminiProvider(TranslationProvider):
    name = "gemini"

    def translate(self, client: "LLMClient", task: TranslationTask) -> None:
        client._translate_by_gemini(task)


_PROVIDER_TYPES = {
    "openai": OpenAIProvider,
    "openai_compatible": OpenAICompatibleProvider,
    "lm_studio": LMStudioProvider,
    "llama_cpp": LlamaCppProvider,
    "gemini": GeminiProvider,
}


class LLMClient():

    class LLM_TYPE:
        GPT = 'GPT'
        GEMINI = 'Gemini'

    def __init__(self,
                 llm_type: str,
                 model: str,
                 prompt: str,
                 history_size: int,
                 proxy: str,
                 use_json_result: bool,
                 gemini_base_url: str = None,
                 glossary: dict = None,
                 model_family: str = "auto",
                 output_format: str = "auto",
                 max_output_tokens: int = 128,
                 provider: str | None = None,
                 glossary_audit_enabled: bool = False,
                 hy_mt2_optimizer_enabled: bool = False,
                 hy_mt2_context_window: int = 3,
                 hy_mt2_max_context_chars: int = 1000,
                 hy_mt2_max_terms: int = 10,
                 hy_mt2_style: bool = True,
                 hy_mt2_style_text: str = "",
                 hy_mt2_preferences: str = "",
                 hy_mt2_debug: bool = False,
                 hy_mt2_aliases: str | None = None,
                 hy_mt2_glossary_folder: str | None = None,
                 replay_response_hook=None,
                 translation_target_language: str | None = None,
                 index_translate_optimizer_enabled: bool = False,
                 index_translate_context_window: int = 3,
                 index_translate_max_context_chars: int = 1000,
                 index_translate_max_terms: int = 10,
                 index_translate_style: bool = True,
                 index_translate_style_text: str = "",
                 index_translate_preferences: str = "",
                 index_translate_debug: bool = False,
                 index_translate_aliases: str | None = None,
                 index_translate_glossary_folder: str | None = None,
                 api_key: str | None = None,
                 base_url: str | None = None,
                 request_timeout: float = 30.0,
                 hy_mt2_native_mt3: bool = False,
                 contextual_disambiguation: bool = False,
                 session_glossary: "dict | None" = None) -> None:
        if llm_type not in (self.LLM_TYPE.GPT, self.LLM_TYPE.GEMINI):
            raise ValueError(f'Unknow LLM type: {llm_type}')
        print(f'{INFO}Using {model} API as translation engine.')
        self.api_key = api_key
        self.base_url = base_url
        self.request_timeout = max(1.0, float(request_timeout))
        self.llm_type = llm_type
        self.model = model
        self.prompt = prompt
        self.translation_target_language = translation_target_language
        if translation_target_language is None:
            # Legacy CLI callers express the target only through the prompt.
            if re.search(r"繁[體体]中文|traditional\s+chinese|zh[-_]hant|zh[-_]tw|zh[-_]hk|繁中|正體中文", prompt, re.IGNORECASE):
                self.translation_target_language = "Traditional Chinese"
        self.history_size = history_size
        self.proxy = str(proxy).strip() if proxy and str(proxy).strip() else None
        # The Google SDK appends its own API version to the base URL.
        self.gemini_base_url = re.sub(r"/v1(?:beta)?/?$", "", gemini_base_url) if gemini_base_url else None
        self.glossary = glossary or {}
        provider = provider or (
            "gemini" if llm_type == self.LLM_TYPE.GEMINI else (
                "openai_compatible" if os.environ.get("OPENAI_BASE_URL") else "openai"
            )
        )
        self.provider = provider
        self.provider_adapter = _PROVIDER_TYPES.get(provider, OpenAIProvider)()
        self.model_family = resolve_model_family(model_family, model, provider)
        self.capabilities = get_capabilities(self.model_family)
        requested_format = "json" if use_json_result and output_format == "auto" else output_format
        self.output_format = resolve_output_format(requested_format, self.capabilities)
        self.prompt_strategy = create_prompt_strategy(self.model_family, prompt, self.output_format)
        from .hy_mt2_optimizer import resolve_optimizer_settings
        resolved_optimizer = resolve_optimizer_settings({
            "hy_mt2_optimizer_enabled": hy_mt2_optimizer_enabled,
            "hy_mt2_context_window": hy_mt2_context_window,
            "hy_mt2_max_context_chars": hy_mt2_max_context_chars,
            "hy_mt2_max_terms": hy_mt2_max_terms,
            "hy_mt2_style": hy_mt2_style,
            "hy_mt2_style_text": hy_mt2_style_text,
            "hy_mt2_preferences": hy_mt2_preferences,
            "hy_mt2_debug": hy_mt2_debug,
            "hy_mt2_aliases": hy_mt2_aliases,
            "hy_mt2_glossary_folder": hy_mt2_glossary_folder,
            "index_translate_optimizer_enabled": index_translate_optimizer_enabled,
            "index_translate_context_window": index_translate_context_window,
            "index_translate_max_context_chars": index_translate_max_context_chars,
            "index_translate_max_terms": index_translate_max_terms,
            "index_translate_style": index_translate_style,
            "index_translate_style_text": index_translate_style_text,
            "index_translate_preferences": index_translate_preferences,
            "index_translate_debug": index_translate_debug,
            "index_translate_aliases": index_translate_aliases,
            "index_translate_glossary_folder": index_translate_glossary_folder,
        }, self.model_family)
        self.hy_mt2_context = None
        self.hy_mt2_debug = resolved_optimizer.debug
        self.family_optimizer_enabled = resolved_optimizer.enabled
        # Opt-in replay observer. Normal runtime never stores raw model content.
        self.replay_response_hook = replay_response_hook
        if resolved_optimizer.enabled and resolved_optimizer.settings is not None:
            from .hy_mt2_context import SourceContext
            self.hy_mt2_context = SourceContext(resolved_optimizer.settings.context_window)
            self.prompt_strategy.optimizer_settings = resolved_optimizer.settings
            self.glossary = resolved_optimizer.merge_glossary(self.glossary)
        from .hy_mt3 import TermIndex
        self.mt3_terms = None
        if (self.model_family == "hy_mt2" and self.translation_target_language
                and (hy_mt2_native_mt3 or re.search(r"hy[-_ ]?mt3", f"{model} {model_family}", re.I))):
            self.mt3_terms = TermIndex(self.glossary)
        self.contextual_disambiguation = bool(contextual_disambiguation)
        self.session_glossary = dict(session_glossary) if session_glossary else {}
        self._context_tracker = None
        self.glossary_auditor = TranslationGlossaryAuditor(
            self.glossary,
            enabled=glossary_audit_enabled, term_index=self.mt3_terms,
            normalize_output=lambda text: normalize_translation_output(text, self.translation_target_language),
        )
        self._preview_glossary_folder = resolved_optimizer.glossary_folder
        self._preview_aliases = resolved_optimizer.aliases_raw
        self._glossary_norm_cache: dict[tuple[str | None, object, object, str], str] = {}
        self._context_generation = 0
        self.max_output_tokens = max(16, int(max_output_tokens or 128))
        self.history_pairs = deque(maxlen=max(3 if self.family_optimizer_enabled else 0, history_size))
        self._pending_sources = {}
        self._sources = deque(maxlen=self.history_pairs.maxlen)
        self._history_lock = threading.Lock()
        self._openai_clients = {}
        self._http_state = threading.local()
        self._gemini_clients = {}
        self._clients_lock = threading.Lock()
        self._shadow_counts = Counter()
        self._shadow_counts_lock = threading.RLock()
        self._shadow_attempts = 0
        from .glossary_optimizer import GlossaryHitTracker, TermCandidateCollector
        self._glossary_hit_tracker = GlossaryHitTracker()
        candidate_path = os.environ.get("STREAM_TRANSLATOR_TERM_CANDIDATE_PATH", "").strip() or None
        self._term_candidate_collector = TermCandidateCollector(
            known_terms=self.glossary.keys(),
            persist_path=candidate_path,
        )
        print(
            f"{INFO}Translation policy: provider={provider}, family={self.model_family}, "
            f"format={self.output_format}, max_tokens={self.max_output_tokens}"
        )

    def _history_snapshot(self) -> tuple[str, str]:
        if not self.history_size:
            return "", ""
        with self._history_lock:
            if not self.history_pairs:
                return "", ""
            return self.history_pairs[-1]

    def set_session_glossary(self, entries: "dict | None") -> None:
        with self._history_lock:
            self.session_glossary = dict(entries) if entries else {}

    def reset_context(self):
        with self._history_lock:
            self._context_generation += 1
            self.history_pairs.clear()
            self._sources.clear()
            self._pending_sources.clear()
            if self.hy_mt2_context is not None:
                self.hy_mt2_context.clear()
            if self._context_tracker is not None:
                self._context_tracker.reset()

    def prepare_translation_request(self, source_text, segment_id=0, previous_sources=(),
                                    candidates=None, preserve_elements=(), repair=False, residual_kana=()):
        source_text = strip_unknown_token(source_text)
        previous_sources = tuple(strip_unknown_token(source) for source in previous_sources)
        import re
        if self.family_optimizer_enabled and not preserve_elements:
            preserve_elements = tuple(dict.fromkeys(re.findall(r"https?://[^\s<>]+|(?<!\w)@[A-Za-z0-9_]+", source_text)))
        settings = getattr(self.prompt_strategy, "optimizer_settings", None)
        glossary = self.glossary
        context_terms = {}
        if self.mt3_terms is not None:
            from .hy_mt3 import select_terms
            previous_sources = tuple(line for line in previous_sources if line.strip() != source_text.strip())
            if self.contextual_disambiguation and not repair:
                with self._history_lock:
                    if self._context_tracker is None:
                        from .context_glossary import SessionContextTracker
                        self._context_tracker = SessionContextTracker()
                    self._context_tracker.update(source_text)
                    glossary, context_terms = select_terms(
                        self.mt3_terms, source_text, previous_sources, settings, repair, preserve_elements,
                        contextual_disambiguation=True, session_glossary=self.session_glossary,
                        context_tracker=self._context_tracker,
                        hit_scores=self._glossary_hit_tracker.score)
            else:
                glossary, context_terms = select_terms(self.mt3_terms, source_text, previous_sources,
                                                       settings, repair, preserve_elements,
                                                       hit_scores=self._glossary_hit_tracker.score)
            if not repair and glossary:
                self._glossary_hit_tracker.record_hits(glossary)
        elif self.family_optimizer_enabled:
            glossary = _matching_glossary(source_text, glossary, settings.max_terms)
            if self.contextual_disambiguation and not repair:
                from .context_glossary import SessionContextTracker, resolve_contextual_terms
                with self._history_lock:
                    if self._context_tracker is None:
                        self._context_tracker = SessionContextTracker()
                    self._context_tracker.update(source_text)
                    resolved = resolve_contextual_terms(
                        source_text, previous_sources, existing_hits=glossary,
                        session_glossary=self.session_glossary,
                        limit=max(0, settings.max_terms - len(glossary)),
                        context_tracker=self._context_tracker)
                if resolved:
                    glossary = {**resolved, **glossary}
        request = TranslationRequest(
            segment_id=segment_id, source_text=source_text,
            previous_sources=tuple(previous_sources), glossary=glossary,
            mt3_context_terms=context_terms if self.mt3_terms is not None else None,
            target_language=self.translation_target_language or "Traditional Chinese",
            candidates=candidates, preserve_elements=tuple(preserve_elements),
            repair=repair, session_id=self._context_generation,
            residual_kana=tuple(residual_kana) if repair else ())
        strategy = self.prompt_strategy
        if repair and settings is not None and self.model_family == "hy_mt2":
            strategy = create_prompt_strategy(self.model_family, self.prompt, self.output_format)
            strategy.optimizer_settings = replace(settings, context_window=0, style=False,
                                                  style_text="", preferences="")
        return request, strategy.prepare(request)

    def submit_source(self, task):
        # Capture once, before starting a worker. Repairs reuse the same snapshot.
        with self._history_lock:
            task._source_generation = self._context_generation
            # Concurrent prompts can see earlier in-flight sources. Only successes
            # enter durable history. Backlog and breaker skips never submit a source.
            context = self.hy_mt2_context
            sources = context.snapshot() if context is not None else tuple(self._sources)
            limit = context._sources.maxlen if context is not None else self._sources.maxlen
            task._source_snapshot = (sources + tuple(self._pending_sources.values()))[-limit:] if limit else ()
            if task.transcript:
                self._pending_sources[task] = task.transcript

    def finish_source(self, task):
        with self._history_lock:
            source = self._pending_sources.pop(task, None)
            if (source and not getattr(task, "_translation_expired", False)
                    and task.translation and not task.translation_failed):
                if self.hy_mt2_context is not None:
                    self.hy_mt2_context.append(source)
                self._sources.append(source)
                self.history_pairs.append((source, task.translation))

    def retire_translation(self, task):
        with self._history_lock:
            reason = None
            if task._source_generation != self._context_generation:
                reason = "stale_result"
            elif self.family_optimizer_enabled and echoes_history(
                    getattr(task, "_family_request", None) or TranslationRequest(task.segment_id, task.transcript),
                    getattr(task, "_mt3_unfolded", None) or task.translation, tuple(self.history_pairs)):
                reason = "context_echo_rejected"
            if reason:
                task.translation = ""
                task.translation_failed = True
                task.translation_error = reason
                task.translation_validation_reasons = (reason,)
                task.translation_validation_rejected = reason == "stale_result" or task._translation_attempts >= 2
                task._family_repair = reason != "stale_result"
                task._attempt_validation = (reason,)
                task._family_failure_reasons = getattr(task, "_family_failure_reasons", ()) + (reason,)
                self._restore_family_term_candidate(task)
                task.translation_kana_fallback = False
                task.translation_result = replace(task.translation_result, translation=task.translation,
                    error=task.translation_error, validation_reasons=task.translation_validation_reasons,
                    translation_kana_fallback=False)
        self._report_attempt(task, reason)

    def _report_attempt(self, task, reason=None):
        event = getattr(task, "_pending_replay", None)
        if event is not None:
            task._pending_replay = None
            if reason:
                event["output_validation_reason"] = reason
            try:
                self.replay_response_hook(task, event)
            except Exception:
                pass
        try:
            request_log.log_attempt(self, task, (task.latency_trace.translation_finished_at
                                                - task._llm_latency_started_at) * 1000)
        except Exception:
            pass
        if task.translation:
            try:
                self.glossary_auditor.audit(task)
            except Exception as audit_error:
                _log_failure(task, audit_error, self.api_key, "WARNING")

    def _prepare_prompt(self, task: TranslationTask):
        if hasattr(task, "_source_snapshot"):
            previous_sources = task._source_snapshot
            previous_original = previous_sources[-1] if previous_sources else ""
            previous_translation = ""
        else:
            previous_original, previous_translation = self._history_snapshot()
            if self.hy_mt2_context is not None:
                previous_sources = self.hy_mt2_context.snapshot()
            else:
                with self._history_lock:
                    previous_sources = tuple(source for source, _ in self.history_pairs)
        request, prepared = self.prepare_translation_request(
            task.transcript or "", task.segment_id, previous_sources,
            getattr(task, "translation_candidates", None),
            getattr(task, "translation_preserve_elements", ()),
            getattr(task, "_family_repair", False),
            getattr(task, "_family_residual_kana", ()))
        if not self.family_optimizer_enabled and self.model_family != "index_translate":
            request = replace(request, previous_original=previous_original,
                              previous_translation=previous_translation)
            prepared = self.prompt_strategy.prepare(request)
        if hasattr(task, "_source_generation"):
            request = replace(request, session_id=task._source_generation)
        task._family_request = request
        # Compared against rejected output by the request log, never written.
        task._attempt_prompt_text = f"{prepared.system_instruction or ''}\n{prepared.user_content or ''}"
        if self.hy_mt2_debug:
            print(f'[DEBUG] [FAMILY OPTIMIZER] PROMPT={prepared.user_content!r}', file=sys.stderr, flush=True)
        return prepared

    def close(self):
        """Close this client's cached transports after its owner has finished."""
        with self._clients_lock:
            clients = (*self._openai_clients.values(), *self._gemini_clients.values())
            self._openai_clients.clear()
            self._gemini_clients.clear()
        self.print_shadow_summary(skip_if_unchanged=True)
        for client in clients:
            close = getattr(client, "close", None)
            if callable(close):
                close()

    def print_shadow_summary(self, skip_if_unchanged=False):
        with self._shadow_counts_lock:
            counts = " ".join(f"{event}={self._shadow_counts[event]}" for event in (
                "fixed_term_normalization_mismatch", "finish_reason_length", "long_repetition_shadow",
            ))
            # close() after the pipeline's own end-of-stream summary would only repeat it.
            if skip_if_unchanged and counts == getattr(self, "_shadow_summary_last_printed", None):
                return
            self._shadow_summary_last_printed = counts
            print(f"[INFO] Translation shadow diagnostics {counts}", file=sys.stderr, flush=True)

    def translate_preview(self, text: str, context=None, diagnostic_glossary=None):
        import re
        context = context or []
        history = tuple((str(item.get("source", "")), str(item.get("target", "")))
                        for item in context)
        for source, target in history:
            if target:
                self._append_history_message(source, target)
            elif source:
                # Explicit preview context can contain sources without an existing
                # translation. Preserve that distinction for echo validation.
                if self.hy_mt2_context is not None:
                    self.hy_mt2_context.append(source)
                if self.history_size or self.family_optimizer_enabled:
                    with self._history_lock:
                        self.history_pairs.append((source, ""))
        # No audio: the packaged GUI backend runs previews without numpy.
        task = TranslationTask(None, (0, 0))
        task.transcript = text
        task._translation_attempts = 1
        task.start_time = datetime.now(timezone.utc)
        task._translation_timeout = self.request_timeout
        task._preview_deadline = time.perf_counter() + self.request_timeout
        attempts = []
        old_hook = self.replay_response_hook
        self.replay_response_hook = lambda task, event: attempts.append(event)
        preview_started = time.perf_counter()
        try:
            self.translate(task)
            if (task.translation_failed and getattr(task, "_family_repair", False)
                    and time.perf_counter() < task._preview_deadline
                    and not _is_task_timeout(task, task._translation_timeout)):
                task._translation_attempts = 2
                task.translation_failed = False
                task.translation_error = None
                task.translation_validation_rejected = False
                task.translation_validation_reasons = ()
                self.translate(task)
        finally:
            self.replay_response_hook = old_hook
        if time.perf_counter() >= task._preview_deadline:
            task.translation = ""
            task.translation_failed = True
            task.translation_kana_fallback = False
            task.translation_error = "preview_deadline_expired"
            task.translation_validation_reasons = ("preview_deadline_expired",)
        request = getattr(task, "_family_request", None)
        if request is None:
            request, _ = self.prepare_translation_request(text)
        settings = getattr(self.prompt_strategy, "optimizer_settings", None)
        glossary = dict(self.glossary if diagnostic_glossary is None else diagnostic_glossary)
        if self._preview_glossary_folder:
            from .hy_mt2_glossary import load_glossary_folder
            for source, target in load_glossary_folder(self._preview_glossary_folder).items():
                glossary.setdefault(source, target)
        if self._preview_aliases:
            import json
            for source, target in json.loads(self._preview_aliases).items():
                glossary.setdefault(source, target)
        if self.mt3_terms is not None:
            from .hy_mt3 import TermIndex
            terms = TermIndex(glossary).match(text, settings.max_terms if settings else 20,
                                              request.preserve_elements)
        else:
            terms = _matching_glossary(text, glossary, settings.max_terms if settings else 10)
        diagnostic_request = replace(request, glossary=terms,
            preserve_elements=tuple(dict.fromkeys(re.findall(r"https?://[^\s<>]+|(?<!\w)@[A-Za-z0-9_]+", text))))
        reasons = getattr(task, "translation_validation_reasons", ())
        if not self.family_optimizer_enabled and task.translation_error != "preview_deadline_expired":
            diagnostic_reasons = tuple(issue.code for issue in validate_translation(diagnostic_request, task.translation, history,
                normalize_output=lambda text: normalize_translation_output(text, self.translation_target_language)))
            reasons = tuple(dict.fromkeys(tuple(reasons) + diagnostic_reasons))
        if task.translation_failed and not reasons:
            reasons = ("translation_request_failed",)
        if not (task.translation or "").strip() and "empty_output" not in reasons:
            reasons = tuple(reasons) + ("empty_output",)
        return {"translation": task.translation or "", "glossary_hits": terms,
                "validation": [{"code": code, "severity": "error"} for code in reasons],
                "validation_enforced": self.family_optimizer_enabled, "attempts": attempts,
                "translation_kana_fallback": task.translation_kana_fallback,
                "retry_count": task._translation_attempts - 1,
                "latency_ms": (time.perf_counter() - preview_started) * 1000,
                "error": task.translation_error}

    def _append_history_message(self, source_text: str, assistant_content: str):
        if self.hy_mt2_context is not None and source_text and assistant_content:
            self.hy_mt2_context.append(source_text)
        if (not self.history_size and not self.family_optimizer_enabled) or not source_text or not assistant_content:
            return
        with self._history_lock:
            self._sources.append(source_text)
            self.history_pairs.append((source_text, assistant_content))

    def _record_translation_failure(self, task, exc, key=None):
        # Exception messages can contain transport URLs, headers or credentials.
        task._attempt_error = type(exc).__name__
        task.translation = ""
        task.translation_failed = True
        _classify_failure(task, exc)
        task.translation_error = _masked(str(exc), key or self.api_key)
        code = (exc.code if isinstance(exc, TranslationOutputConversionError)
                else "translation_request_failed")
        task.translation_validation_reasons = (code, "empty_output")
        task._family_failure_reasons = getattr(task, "_family_failure_reasons", ()) + (code, "empty_output")
        task.translation_kana_fallback = False
        if isinstance(exc, TranslationOutputConversionError):
            # Retrying inference cannot repair a missing local dependency.
            task.translation_validation_rejected = True
            task._family_repair = False

    def _normalization_signature(self, text: str):
        return (
            text,
            self.translation_target_language,
            normalize_translation_output,
            normalize_translation_script,
        )

    def _mark_translation_normalized(self, task: TranslationTask, text: str) -> None:
        task._last_normalized_translation = self._normalization_signature(text)

    def _ensure_normalized_translation(self, task: TranslationTask) -> str:
        text = task.translation
        if not text:
            return text
        if getattr(task, "_last_normalized_translation", None) == self._normalization_signature(text):
            return text
        normalized = normalize_translation_output(text, self.translation_target_language)
        task.translation = normalized
        self._mark_translation_normalized(task, normalized)
        return normalized

    def _normalize_glossary_value(self, text: str) -> str:
        if not text:
            return text
        cache = self._glossary_norm_cache
        key = (
            self.translation_target_language,
            normalize_translation_output,
            normalize_translation_script,
            text,
        )
        cached = cache.get(key)
        if cached is not None:
            return cached
        converted = normalize_translation_output(text, self.translation_target_language)
        if len(cache) >= 4096:
            cache.clear()
        cache[key] = converted
        return converted

    def _validate_hy_mt2_output(self, task: TranslationTask, raw_translation=None) -> str | None:
        # Preserve the pre-validation token cleanup without converting leak markers.
        task.translation = strip_unknown_token(task.translation)
        shadow_events = getattr(task, "_attempt_shadow_events", None)
        if shadow_events is not None and has_long_repetition(task.translation or ""):
            shadow_events.append({"event": "long_repetition_shadow"})
        if not self.family_optimizer_enabled:
            request = getattr(task, "_family_request", None)
            if request is not None and request.mt3_context_terms is not None:
                from .hy_mt3 import normalize_subtitle
                task.translation = normalize_subtitle(request, task.translation)
            if not (task.translation or "").strip():
                task._attempt_validation = ("empty_output",)
                self._record_translation_failure(task, ValueError("empty_output"))
                return "empty_output"
            return None
        request = getattr(task, "_family_request", None)
        if request is None:
            request, _ = self.prepare_translation_request(task.transcript or "", task.segment_id)
            task._family_request = request
        attempt_cache: dict[str, str] = {}
        glossary_values = set((request.glossary or {}).values())
        current_translation = task.translation

        def normalize_once(text: str) -> str:
            if not text:
                return text
            cached = attempt_cache.get(text)
            if cached is not None:
                return cached
            if text != current_translation and text in glossary_values:
                converted = self._normalize_glossary_value(text)
            else:
                converted = normalize_translation_output(text, self.translation_target_language)
            attempt_cache[text] = converted
            return converted

        if request.session_id != self._context_generation or getattr(task, "_translation_expired", False) or (task.start_time is not None and _is_task_timeout(task, getattr(task, "_translation_timeout", 0))):
            reasons = ("stale_result",)
        else:
            with self._history_lock:
                history = () if hasattr(task, "_source_snapshot") else tuple(self.history_pairs)
            if request.mt3_context_terms is not None:
                from .hy_mt3 import normalize_subtitle
                # Check individual lines for context echoes before folding subtitle wraps.
                if "\n" in task.translation and hasattr(task, "_source_snapshot"):
                    # In-flight predecessors only become available at ordered retirement.
                    task._mt3_unfolded = (
                        normalize_once(task.translation)
                        if request.target_language == self.translation_target_language
                        else normalize_translation_output(task.translation, request.target_language)
                    )
                if "\n" not in task.translation or not echoes_history(request, task.translation, history):
                    task.translation = normalize_subtitle(request, task.translation)
                    current_translation = task.translation
            reasons = tuple(issue.code for issue in validate_translation(request, task.translation, history,
                normalize_output=normalize_once,
                raw_translation=raw_translation, shadow_events=shadow_events))
        task._attempt_validation = reasons
        task.translation_validation_reasons = reasons
        if not reasons:
            normalized_translation = attempt_cache.get(task.translation)
            if normalized_translation is not None:
                task.translation = normalized_translation
                self._mark_translation_normalized(task, normalized_translation)
            task.translation_error = None
            task.translation_validation_rejected = False
            task.translation_failed = False
            task._family_repair = False
            return None
        task._family_failure_reasons = getattr(task, "_family_failure_reasons", ()) + reasons
        kana_reasons = {"target_language_mismatch", "residual_kana"}
        normalized_request = None

        def get_normalized_request():
            nonlocal normalized_request
            if normalized_request is None:
                normalized_request = replace(
                    request,
                    glossary={
                        source: normalize_once(target) if target else target
                        for source, target in (request.glossary or {}).items()
                    },
                )
            return normalized_request

        if kana_reasons.intersection(reasons):
            task._family_residual_kana = residual_kana_runs(
                get_normalized_request(), normalize_once(task.translation)
            )
        else:
            task._family_residual_kana = ()
        candidates = getattr(task, "_family_kana_candidates", ())
        if set(reasons) <= kana_reasons:
            task._family_kana_candidates = candidates + (task.translation,)
        if reasons == ("fixed_term_missing",) and (task.translation or "").strip():
            task._family_term_candidate = task.translation
            task._family_term_candidate_session = request.session_id
        final_attempt = (getattr(task, "_translation_attempts", 0) >= 2
                         or getattr(task, "_family_final_attempt", False))
        if (final_attempt and "untranslated_source" in reasons
                and set(reasons) <= kana_reasons | {"untranslated_source"}
                and "stale_result" not in task._family_failure_reasons):
            fallback = short_line_fallback(get_normalized_request())
            if fallback is not None:
                task.translation = fallback
                task.translation_failed = False
                task.translation_validation_rejected = False
                task.translation_error = None
                task.translation_validation_reasons = tuple(dict.fromkeys(task._family_failure_reasons))
                task.translation_kana_fallback = True
                task._family_repair = False
                if self.hy_mt2_debug:
                    print(f'[DEBUG] [FAMILY OPTIMIZER] KANA_FALLBACK={task.translation}', file=sys.stderr, flush=True)
                return reasons[0]
        if (final_attempt and set(reasons) <= kana_reasons
                and "stale_result" not in task._family_failure_reasons):
            # Reverse iteration makes equal counts prefer the later attempt.
            candidate = min(reversed(task._family_kana_candidates),
                            key=lambda text: len(re.findall(r"[\u3041-\u3096]", text)))
            # Kana checks only run for Chinese targets, so this is always one.
            candidate = normalize_once(candidate)
            norm_req = get_normalized_request()
            task.translation = (localize_residual_kana(norm_req, candidate)
                if residual_kana_share(norm_req, candidate) < 0.25 else candidate)
            if task.translation == candidate:
                self._mark_translation_normalized(task, task.translation)
            task.translation_failed = False
            task.translation_validation_rejected = False
            task.translation_error = None
            task.translation_validation_reasons = tuple(dict.fromkeys(task._family_failure_reasons))
            task.translation_kana_fallback = True
            task._family_repair = False
            if self.hy_mt2_debug:
                print(f'[DEBUG] [FAMILY OPTIMIZER] KANA_FALLBACK={task.translation}', file=sys.stderr, flush=True)
            return reasons[0]
        if (final_attempt and reasons == ("fixed_term_missing",)
                and "stale_result" not in task._family_failure_reasons
                and (task.translation or "").strip()):
            normalized_translation = attempt_cache.get(task.translation)
            if normalized_translation is not None:
                task.translation = normalized_translation
                self._mark_translation_normalized(task, normalized_translation)
            task.translation_failed = False
            task.translation_validation_rejected = False
            task.translation_error = None
            task.translation_validation_reasons = tuple(dict.fromkeys(task._family_failure_reasons))
            task.translation_kana_fallback = False
            task._family_repair = False
            if self.hy_mt2_debug:
                print(f'[DEBUG] [FAMILY OPTIMIZER] FIXED_TERM_FALLBACK={task.translation}', file=sys.stderr, flush=True)
            return reasons[0]
        task.translation = ""
        task.translation_failed = True
        task._family_repair = reasons != ("stale_result",)
        task.translation_validation_rejected = (getattr(task, "_translation_attempts", 0) != 1
                                                or reasons == ("stale_result",))
        task.translation_error = reasons[0]
        return reasons[0]

    def _translate_by_gpt(self, translation_task: TranslationTask):
        # https://platform.openai.com/docs/api-reference/chat/create?lang=python
        from openai import OpenAI
        import httpx

        if self.api_key is None:
            ApiKeyPool.use_openai_api()
        api_key = self.api_key if self.api_key is not None else os.environ.get("OPENAI_API_KEY")
        client_key = api_key or ""

        def response_started(response):
            # httpx calls this before reading the body. A later ReadError must
            # not replay a request for which the server already sent headers.
            self._http_state.status = response.status_code

        def new_client():
            return OpenAI(
                api_key=api_key, max_retries=0, base_url=self.base_url,
                timeout=self.request_timeout,
                http_client=httpx.Client(
                    proxy=self.proxy, limits=httpx.Limits(keepalive_expiry=4),
                    event_hooks={"response": [response_started]},
                ),
            )

        with self._clients_lock:
            client = self._openai_clients.get(client_key)
            reused = client is not None
            if client is None:
                client = self._openai_clients[client_key] = new_client()

        def send(connection, params):
            self._http_state.status = None
            timeout = _remaining(translation_task, self.request_timeout)
            if timeout != self.request_timeout or hasattr(translation_task, "_preview_deadline"):
                connection = connection.with_options(timeout=timeout, max_retries=0)
            return connection.chat.completions.create(**params)

        def complete(**params):
            try:
                return send(client, params)
            except Exception as exc:
                if (not reused or self._http_state.status is not None
                        or getattr(translation_task, "keepalive_retry_count", 0)
                        or getattr(translation_task, "_breaker_probe", False)
                        or any(getattr(e, "response", None) is not None for e in _causes(exc))
                        or _status(exc) is not None or not any(isinstance(e, httpx.ConnectError)
                            for e in _causes(exc))):
                    raise
                _log_failure(translation_task, exc, api_key, "WARNING")
            # Never close a shared transport underneath another active request.
            translation_task.keepalive_retry_count = 1
            fresh = new_client()
            try:
                return send(fresh, params)
            finally:
                fresh.close()

        prepared = self._prepare_prompt(translation_task)
        messages = []
        if prepared.system_instruction:
            messages.append({'role': 'system', 'content': prepared.system_instruction})
        messages.append({'role': 'user', 'content': prepared.user_content})

        try:
            is_official_openai = self.provider == "openai"
            is_reasoning_model = str(self.model).lower().startswith(("o1", "o3", "o4", "gpt-5"))
            if is_official_openai and is_reasoning_model:
                completion = complete(
                    model=self.model,
                    messages=messages,
                    reasoning_effort='minimal',
                    max_completion_tokens=self.max_output_tokens,
                )
            else:
                create_params = {
                    'model': self.model,
                    'messages': messages,
                    'temperature': prepared.temperature,
                    'top_p': prepared.top_p,
                }
                if is_official_openai:
                    create_params["max_completion_tokens"] = self.max_output_tokens
                    if prepared.output_format == "json":
                        create_params['response_format'] = {"type": "json_object"}
                    else:
                        create_params['stop'] = ['\n']
                else:
                    create_params["max_tokens"] = self.max_output_tokens
                    if self.model_family == "hy_mt2":
                        create_params["extra_body"] = {
                            "top_k": prepared.top_k,
                            "repeat_penalty": prepared.repetition_penalty,
                        }
                    elif self.model_family == "index_translate":
                        # Index-Translate thinks by default, which is far too slow
                        # for live subtitles; this is the model card's switch.
                        create_params["extra_body"] = {
                            "chat_template_kwargs": {"enable_thinking": False},
                        }
                
                completion = complete(**create_params)

            raw_content = completion.choices[0].message.content
            finish_reason = getattr(completion.choices[0], 'finish_reason', None)
            usage = getattr(completion, 'usage', None)
            translation_task._attempt_finish_reason = finish_reason
            self._record_truncation_shadow(translation_task, raw_content)
            translation_task.translation_prompt_tokens = getattr(usage, 'prompt_tokens', None)
            translation_task.translation_completion_tokens = getattr(usage, 'completion_tokens', None)
            message = completion.choices[0].message
            dump_message = getattr(message, 'model_dump', None)
            message_fields = tuple(dump_message(exclude_none=True).keys()) if callable(dump_message) else ('content',)
            # Some local server parsers classify this translation-only family's
            # answer as reasoning. Scope compatibility to completed Index replies.
            content_field = 'content'
            if (self.model_family == 'index_translate' and self.provider != 'openai'
                    and not str(raw_content or '').strip() and finish_reason == 'stop'
                    and not getattr(message, 'tool_calls', None)
                    and not getattr(message, 'function_call', None)
                    and not getattr(message, 'refusal', None)):
                alternate = getattr(completion.choices[0].message, 'reasoning_content', None)
                if isinstance(alternate, str) and alternate.strip():
                    import re
                    if not re.search(r'<think>|</think>|【源文】|(?:^|\n)\s*(?:思考过程|推理过程|Let me think)', alternate, re.IGNORECASE):
                        raw_content = alternate
                        content_field = 'reasoning_content_compat'
            translation_content = raw_content
            think_block_stripped = (self.model_family == "index_translate"
                                    and content_field == 'content'
                                    and isinstance(raw_content, str) and '</think>' in raw_content)
            if think_block_stripped:
                translation_content = raw_content.rsplit('</think>', 1)[1].strip().removeprefix('<think>').strip()
            translation_task._attempt_raw_output = translation_content
            parsed_translation = parse_translation_output(
                translation_content,
                prepared.output_format,
            )
            translation_task.translation = parsed_translation
            validation_reason = self._validate_hy_mt2_output(translation_task, translation_content)
            self._ensure_normalized_translation(translation_task)
            if self.hy_mt2_debug:
                print(f'[DEBUG] [FAMILY OPTIMIZER] RAW_OUTPUT={raw_content!r} VALIDATION={validation_reason!r}',
                      file=sys.stderr, flush=True)
                if think_block_stripped:
                    print('[DEBUG] [FAMILY OPTIMIZER] THINK_BLOCK_STRIPPED=True', file=sys.stderr, flush=True)
                print(f'[DEBUG] [FAMILY OPTIMIZER] FINISH_REASON={finish_reason!r} '
                      f'PROMPT_TOKENS={getattr(usage, "prompt_tokens", None)} '
                      f'COMPLETION_TOKENS={getattr(usage, "completion_tokens", None)} MESSAGE_FIELDS={message_fields!r}',
                      file=sys.stderr, flush=True)
                if content_field != 'content':
                    print('[DEBUG] [FAMILY OPTIMIZER] CONTENT_FIELD=reasoning_content_compat', file=sys.stderr, flush=True)
            if self.replay_response_hook is not None:
                try:
                    translation_task._pending_replay = {
                        "request_id": getattr(completion, "id", None),
                        "provider": self.provider,
                        "model": self.model,
                        "raw_model_response": raw_content,
                        "finish_reason": finish_reason,
                        "content_field": content_field,
                        "completion_tokens": getattr(usage, 'completion_tokens', None),
                        "message_fields": message_fields,
                        "reasoning_content": getattr(completion.choices[0].message, 'reasoning_content', None),
                        "parsed_translation": parsed_translation,
                        "parsing_failure_reason": None if parsed_translation else "empty_parsed_translation",
                        "output_validation_reason": validation_reason,
                        "latency_ms": (time.perf_counter() - translation_task._llm_latency_started_at) * 1000,
                    }
                except Exception:
                    pass  # Replay storage must never change translation outcome.
            usage = getattr(completion, "usage", None)
            if usage is not None:
                translation_task.translation_prompt_tokens = getattr(usage, "prompt_tokens", None)
                translation_task.translation_completion_tokens = getattr(usage, "completion_tokens", None)
            
            # 調試：顯示翻譯結果
            if self.model_family not in {"hy_mt2", "index_translate"} or self.hy_mt2_debug:
                print(f'[DEBUG] GPT 響應: {translation_task.translation[:100] if translation_task.translation else "空"}', flush=True)
            
        except Exception as e:
            self._record_translation_failure(translation_task, e, api_key)
            if self.replay_response_hook is not None:
                try:
                    self.replay_response_hook(translation_task, {
                        "request_id": getattr(locals().get("completion"), "id", None),
                        "provider": self.provider, "model": self.model,
                        "raw_model_response": locals().get("raw_content"),
                        "parsed_translation": locals().get("parsed_translation"),
                        "output_validation_reason": getattr(e, "code", "translation_request_failed"),
                        "parsing_failure_reason": type(e).__name__ if "raw_content" in locals() else None,
                        "request_failure_reason": type(e).__name__ if "raw_content" not in locals() else None,
                        "request_failure_status": getattr(e, "status_code", None),
                        "latency_ms": (time.perf_counter() - translation_task._llm_latency_started_at) * 1000,
                    })
                except Exception:
                    pass
            _log_failure(translation_task, e, api_key, status=getattr(self._http_state, "status", None))
            return
        if not hasattr(translation_task, "_source_snapshot") and not getattr(translation_task, "_translation_expired", False):
            self._append_history_message(translation_task.transcript, translation_task.translation)

    def _translate_by_gemini(self, translation_task: TranslationTask):
        # https://ai.google.dev/tutorials/python_quickstart
        from google import genai
        from google.genai import types

        ApiKeyPool.use_google_api()

        # Google Gen AI expresses transport timeouts in milliseconds.
        http_options = {'timeout': int(self.request_timeout * 1000)}
        if self.proxy:
            http_options['client_args'] = {'proxy': self.proxy}

        if self.gemini_base_url:
            http_options['base_url'] = self.gemini_base_url

        api_key = os.environ.get("GOOGLE_API_KEY")
        client_key = (api_key, self.gemini_base_url, http_options["timeout"], self.proxy)
        with self._clients_lock:
            client = self._gemini_clients.get(client_key)
            if client is None:
                client = genai.Client(api_key=api_key, http_options=http_options)
                self._gemini_clients[client_key] = client

        prepared = self._prepare_prompt(translation_task)
        messages = [{'role': 'user', 'parts': [{'text': prepared.user_content}]}]

        config = types.GenerateContentConfig(
            candidate_count=1,
            temperature=prepared.temperature,
            top_p=prepared.top_p,
            max_output_tokens=self.max_output_tokens,
            stop_sequences=None if prepared.output_format == "json" else ['\n'],
            system_instruction=prepared.system_instruction,
            thinking_config=_gemini_thinking_config(types, self.model),
            response_mime_type='application/json' if prepared.output_format == "json" else 'text/plain',
            safety_settings=[
                types.SafetySetting(category='HARM_CATEGORY_HARASSMENT', threshold='BLOCK_NONE'),
                types.SafetySetting(category='HARM_CATEGORY_HATE_SPEECH', threshold='BLOCK_NONE'),
                types.SafetySetting(category='HARM_CATEGORY_SEXUALLY_EXPLICIT', threshold='BLOCK_NONE'),
                types.SafetySetting(category='HARM_CATEGORY_DANGEROUS_CONTENT', threshold='BLOCK_NONE')
            ])

        try:
            remaining = _remaining(translation_task, self.request_timeout)
            # Per-request options avoid caching a new Gemini client for every deadline.
            if remaining < self.request_timeout:
                config.http_options = types.HttpOptions(timeout=max(1, int(remaining * 1000)))
            response = client.models.generate_content(model=self.model, contents=messages, config=config)
            candidates = getattr(response, "candidates", None)
            reason = getattr(candidates[0], "finish_reason", None) if candidates else None
            translation_task._attempt_finish_reason = getattr(reason, "name", reason)
            usage = getattr(response, "usage_metadata", None)
            translation_task.translation_prompt_tokens = getattr(usage, "prompt_token_count", None)
            translation_task.translation_completion_tokens = getattr(usage, "candidates_token_count", None)
            translation_task._attempt_raw_output = response.text
            self._record_truncation_shadow(translation_task, translation_task._attempt_raw_output)
            translation_task.translation = parse_translation_output(response.text, prepared.output_format)
            self._validate_hy_mt2_output(translation_task, response.text)
            self._ensure_normalized_translation(translation_task)
        except Exception as e:
            self._record_translation_failure(translation_task, e, api_key)
            _log_failure(translation_task, e, api_key)
            return
        if not hasattr(translation_task, "_source_snapshot") and not getattr(translation_task, "_translation_expired", False):
            self._append_history_message(translation_task.transcript, translation_task.translation)

    @staticmethod
    def _record_truncation_shadow(task: TranslationTask, raw_output):
        shadow_events = getattr(task, "_attempt_shadow_events", None)
        if shadow_events is None or task._attempt_finish_reason not in ("length", "MAX_TOKENS"):
            return
        source_length = len(task.transcript or "")
        output_length = len(raw_output) if isinstance(raw_output, str) else 0
        shadow_events.append({
            "event": "finish_reason_length",
            "source_length": source_length,
            "output_length": output_length,
            "ratio": output_length / source_length if source_length else None,
        })

    def _restore_family_term_candidate(self, task: TranslationTask):
        candidate = getattr(task, "_family_term_candidate", None)
        failure_reasons = getattr(task, "_family_failure_reasons", ())
        if (not task.translation_failed or task.translation or not candidate
                # A context reset since the candidate was made: it belongs to the old context.
                or getattr(task, "_family_term_candidate_session", None) != self._context_generation
                or not (task._translation_attempts >= 2 or getattr(task, "_family_final_attempt", False))
                or "stale_result" in failure_reasons
                or getattr(task, "_translation_expired", False)
                or (task.start_time is not None
                    and _is_task_timeout(task, getattr(task, "_translation_timeout", 0)))):
            return
        try:
            task.translation = normalize_translation_output(candidate, self.translation_target_language)
        except TranslationOutputConversionError as exc:
            self._record_translation_failure(task, exc)
            return
        task.translation_failed = False
        task.translation_validation_rejected = False
        task.translation_error = None
        task._family_repair = False
        task.translation_kana_fallback = False
        task.translation_validation_reasons = tuple(dict.fromkeys(getattr(
            task, "_family_failure_reasons",
            ("fixed_term_missing",) + task.translation_validation_reasons,
        )))
        if not hasattr(task, "_source_snapshot") and not getattr(task, "_translation_expired", False):
            self._append_history_message(task.transcript, task.translation)
        if self.hy_mt2_debug:
            print(f'[DEBUG] [FAMILY OPTIMIZER] FIXED_TERM_CANDIDATE={task.translation}', file=sys.stderr, flush=True)

    def translate(self, translation_task: TranslationTask):
        llm_started_at = time.perf_counter()
        translation_task._llm_type = self.llm_type
        first_attempt = translation_task._llm_first_started_at is None
        if first_attempt:
            translation_task._llm_first_started_at = llm_started_at
            translation_task.latency_trace.translation_started_at = llm_started_at
        if not first_attempt:
            translation_task.translation_retry_count = max(0, translation_task._translation_attempts - 1)
            if getattr(translation_task, "_llm_retry_started_at", None) is None:
                translation_task._llm_retry_started_at = llm_started_at
        translation_task._transport_failed = False
        translation_task._attempt_validation = ()
        translation_task._attempt_shadow_events = []
        translation_task._mt3_unfolded = None
        translation_task._attempt_raw_output = None
        translation_task._attempt_prompt_text = ""
        translation_task._attempt_finish_reason = None
        translation_task._attempt_error = None
        translation_task._last_normalized_translation = None
        translation_task.translation_prompt_tokens = None
        translation_task.translation_completion_tokens = None
        translation_task._llm_latency_started_at = llm_started_at
        translation_task.translation_provider = self.provider
        translation_task.translation_model = self.model
        if first_attempt and translation_task.translation_queued_at is not None:
            translation_task.translation_queue_latency_ms = (
                llm_started_at - translation_task.translation_queued_at
            ) * 1000
        try:
            self.provider_adapter.translate(self, translation_task)
            if translation_task.translation:
                self._ensure_normalized_translation(translation_task)
                if not hasattr(translation_task, "_preview_deadline") and not translation_task.translation_failed:
                    try:
                        self._term_candidate_collector.record_pair(
                            translation_task.transcript or "", translation_task.translation
                        )
                    except Exception:
                        pass
            if not translation_task.translation_failed and not (translation_task.translation or "").strip():
                self._record_translation_failure(translation_task, ValueError("empty_output"))
        except Exception as exc:
            self._record_translation_failure(translation_task, exc)
            _log_failure(translation_task, exc, self.api_key)
        finally:
            try:
                self._restore_family_term_candidate(translation_task)
            except Exception as restore_error:
                # The bookkeeping below must always run, or the task stays in flight.
                _log_failure(translation_task, restore_error, self.api_key, "WARNING")
            translation_task.latency_trace.translation_finished_at = time.perf_counter()
            translation_task.llm_latency_ms = (translation_task.latency_trace.translation_finished_at - translation_task._llm_first_started_at) * 1000
            retry_started_at = getattr(translation_task, "_llm_retry_started_at", None)
            if retry_started_at is not None:
                translation_task.translation_retry_ms = (translation_task.latency_trace.translation_finished_at - retry_started_at) * 1000
            with self._shadow_counts_lock:
                self._shadow_counts.update(event["event"] for event in translation_task._attempt_shadow_events)
                self._shadow_attempts += 1
                if self._shadow_attempts % 200 == 0:
                    self.print_shadow_summary()
            translation_task.translation_result = TranslationResult(
                segment_id=translation_task.segment_id,
                translation=translation_task.translation or "",
                provider=self.provider,
                model=self.model,
                queue_latency_ms=translation_task.translation_queue_latency_ms,
                generation_latency_ms=translation_task.llm_latency_ms,
                prompt_tokens=translation_task.translation_prompt_tokens,
                completion_tokens=translation_task.translation_completion_tokens,
                error=translation_task.translation_error,
                validation_reasons=getattr(translation_task, "translation_validation_reasons", ()),
                matched_terms=getattr(getattr(translation_task, "_family_request", None), "glossary", {}),
                translation_kana_fallback=translation_task.translation_kana_fallback,
                retry_count=max(0, translation_task._translation_attempts - 1),
            )
            if self.hy_mt2_debug:
                print(f'[DEBUG] [FAMILY OPTIMIZER] OUTPUT={translation_task.translation!r}', file=sys.stderr, flush=True)
            if not translation_task.translation or not hasattr(translation_task, "_source_snapshot"):
                self._report_attempt(translation_task)
            translation_task._translation_inflight = False


def _gemini_thinking_config(types, model):
    if str(model).lower().removeprefix("models/").startswith("gemini-2.5-flash"):
        # A zero budget disables thinking for Gemini 2.5 Flash.
        return types.ThinkingConfig(thinking_budget=0, include_thoughts=False)
    return types.ThinkingConfig(include_thoughts=False)


class _CircuitBreaker:
    def __init__(self, threshold):
        self.threshold = max(1, int(threshold))
        self.failures = 0
        self.cooldown = 5
        self.until = 0
        self.probe = None
        self.generation = 0

    def blocked(self):
        return self.probe is not None or time.monotonic() < self.until

    def admit(self, task):
        task._breaker_generation = self.generation
        task._breaker_probe = bool(self.until)
        if self.until:
            self.probe = task
            print("[WARNING] 翻譯服務半開，嘗試恢復連線", file=sys.stderr, flush=True)

    def ignore(self, task):
        if self.probe is task:
            self.probe = None

    def record(self, task, failed):
        if getattr(task, "_breaker_generation", None) != self.generation:
            return
        if not failed:
            self.failures = 0
            if self.probe is task:
                self.probe = None
                self.until = 0
                self.cooldown = 5
                print("[WARNING] 翻譯服務已恢復，關閉斷路器", file=sys.stderr, flush=True)
            return
        self.failures += 1
        if self.probe is task or self.failures >= self.threshold:
            self.generation += 1  # Ignore late completions from before this outage.
            self.probe = None
            self.until = time.monotonic() + self.cooldown
            print(f"[WARNING] 翻譯服務連線失敗，暫停 {self.cooldown} 秒", file=sys.stderr, flush=True)
            self.cooldown = min(60, self.cooldown * 2)


def _skip(task, reason):
    task.translation = ""
    task.translation_failed = True
    task.translation_error = reason
    task.translation_validation_reasons = (reason,)
    task.translation_validation_rejected = True
    task.translation_result = TranslationResult(task.segment_id, error=reason, validation_reasons=(reason,))
    task.latency_trace.translation_finished_at = time.perf_counter()
    if reason == "translation_timeout":
        task._translation_expired = True
    task._skipped = True


class ParallelTranslator(LoopWorkerBase):
    def __init__(self, llm_client: LLMClient, timeout: float, retry_if_translation_fails: bool,
                 max_concurrency: int = 2, backlog_limit=8, backlog_max_age=20, breaker_threshold=3,
                 deadline_floor=1.5):
        self.llm_client = llm_client
        self.timeout = timeout
        self.retry_if_translation_fails = retry_if_translation_fails
        self.max_concurrency = max(1, int(max_concurrency))
        self.reorder_limit = self.max_concurrency * 4
        self.backlog_limit = max(1, int(backlog_limit))
        self.backlog_max_age = float(backlog_max_age)
        self.deadline_floor = max(0, deadline_floor)
        self.breaker = _CircuitBreaker(breaker_threshold)
        self.processing_queue = deque()
        self._scheduler_events = queue.Queue()
        self._running = set()
        self._workers = 0
        self._shutdown = False
        self._worker_lock = threading.Lock()

    @property
    def is_busy(self) -> bool:
        with self._worker_lock:
            return self._workers > 0 or bool(self._running)

    def _trigger(self, task: TranslationTask):
        if task._translation_inflight:
            return
        if not task.start_time:
            task.start_time = datetime.now(timezone.utc)
        _enqueue_time(task)
        if not task._translation_attempts and hasattr(self.llm_client, "submit_source"):
            self.llm_client.submit_source(task)
        self.breaker.admit(task)
        task._deadline_floor = self.deadline_floor
        task._translation_timeout = self.timeout
        task.translation_failed = False
        task.translation_error = None
        task.llm_latency_ms = None
        task._family_final_attempt = not self.retry_if_translation_fails
        task._translation_attempts += 1
        task._translation_inflight = True
        task._transport_failed = False
        task._request_timed_out = False
        task._completed_at = None
        with self._worker_lock:
            self._workers += 1
        threading.Thread(target=self._translate_and_notify, args=(task,), daemon=True).start()

    def _translate_and_notify(self, task):
        try:
            self.llm_client.translate(task)
        except Exception as exc:
            _log_failure(task, exc, getattr(self.llm_client, "api_key", None))
            _classify_failure(task, exc)
            task.translation_failed = True
            task.translation_error = type(exc).__name__
            task.translation = ""
        finally:
            task._translation_inflight = False
            task._completed_at = time.monotonic()
            self._release_worker()
            self._scheduler_events.put(("completed", task))

    def _release_worker(self, shutdown=False):
        # A timed-out HTTP request can outlive the output sentinel.
        with self._worker_lock:
            if shutdown:
                self._shutdown = True
            else:
                self._workers -= 1
            close = self._shutdown and not self._workers
        if close and hasattr(self.llm_client, "close"):
            self.llm_client.close()

    def _can_retry(self, task):
        return (self.retry_if_translation_fails and task.translation_failed
                and not task.translation_validation_rejected and task._translation_attempts < 2
                and not self.breaker.blocked() and not getattr(task, "_deadline_short", False)
                and not self._out_of_budget(task))

    def _out_of_budget(self, task):
        return self.timeout and _enqueue_time(task) + self.timeout - time.monotonic() <= self.deadline_floor

    def _retrigger_failed_tasks(self, *, track_completion=False):
        for task in self.processing_queue:
            if len(self._running) >= self.max_concurrency:
                break
            if task not in self._running and not task._translation_inflight and self._can_retry(task):
                self._trigger(task)
                if track_completion:
                    self._running.add(task)

    def _mark_timeout_latency(self, task):
        _mark_timeout_latency(task)

    def _get_results(self):
        results = []
        while self.processing_queue:
            task = self.processing_queue[0]
            running = task in self._running or task._translation_inflight
            expired = _is_task_timeout(task, self.timeout)
            if running and (not expired or getattr(task, "_completed_at", None) is not None):
                # Consume the completion event before classifying a finished call.
                break
            if getattr(task, "_skipped", False):
                pass
            elif getattr(task, "_deadline_short", False) or (expired and (
                    running or (getattr(task, "_completed_at", None) or 0) > _enqueue_time(task) + self.timeout)):
                task._translation_expired = True
                if running:
                    self.breaker.ignore(task)
                    # Detach the exported result from any late provider writes.
                    task = copy(task)
                    task.latency_trace = copy(task.latency_trace)
                    task._translation_inflight = False
                self._mark_timeout_latency(task)
                _skip(task, "translation_timeout")
                print("[WARNING] 翻譯逾時，保留原文", file=sys.stderr, flush=True)
            else:
                if task.translation and hasattr(task, "_source_snapshot"):
                    self.llm_client.retire_translation(task)
                if self._can_retry(task):
                    break
                if not task.translation:
                    print("[WARNING] 翻譯失敗，保留原文", file=sys.stderr, flush=True)
            original = self.processing_queue.popleft()
            if hasattr(original, "_source_snapshot"):
                self.llm_client.finish_source(original)
            task.latency_trace.translation_retired_at = time.perf_counter()
            results.append(task)
        return results

    def loop(self, input_queue, output_queue):
        try:
            self._schedule(input_queue, output_queue)
        finally:
            self._release_worker(shutdown=True)
        output_queue.put(None)

    def _schedule(self, input_queue, output_queue):
        pending = deque()
        input_complete = False
        # Bound input events and pending together. One extra credit lets
        # the oldest waiting task be skipped as soon as the limit is crossed.
        credits = threading.Semaphore(self.backlog_limit + 1)

        def forward_input():
            while True:
                credits.acquire()
                task = input_queue.get()
                if task is not None:
                    _enqueue_time(task)
                self._scheduler_events.put(("input", task))
                if task is None:
                    return

        threading.Thread(target=forward_input, daemon=True).start()
        skipped = 0
        refilling = False
        while True:
            for task in self._get_results():
                output_queue.put(task)
            self._retrigger_failed_tasks(track_completion=True)
            while pending and not refilling and len(self.processing_queue) < self.reorder_limit:
                task = pending[0]
                age = time.monotonic() - task._queued_monotonic
                busy = len(self._running) >= self.max_concurrency
                if task._blocked_at_arrival or self.breaker.blocked():
                    _skip(task, "circuit_open")
                elif age >= self.backlog_max_age or len(pending) > self.backlog_limit:
                    skipped += 1
                    # When the reorder buffer fills, older inputs may still be
                    # upstream. Refill the lookahead before spending a free slot.
                    refilling = len(pending) > self.backlog_limit and not input_queue.empty()
                    _skip(task, "translation_backlog")
                    print(f"[WARNING] 翻譯佇列積壓，已略過 {skipped} 筆", file=sys.stderr, flush=True)
                elif self._out_of_budget(task):
                    _skip(task, "translation_timeout")
                    print("[WARNING] 翻譯排隊逾時，保留原文", file=sys.stderr, flush=True)
                elif busy:
                    break
                else:
                    self._trigger(task)
                    self._running.add(task)
                self.processing_queue.append(pending.popleft())
                credits.release()

            if input_complete and not pending and not self.processing_queue:
                return
            waits = []
            if self.processing_queue:
                head = self.processing_queue[0]
                if head not in self._running and not self._can_retry(head):
                    continue
                if self.timeout:
                    waits.append(head._queued_monotonic + self.timeout)
            if pending and not refilling and len(self.processing_queue) < self.reorder_limit:
                limit = min(self.timeout, self.backlog_max_age) if self.timeout else self.backlog_max_age
                waits.append(pending[0]._queued_monotonic + limit)
            wait = max(0, min(waits) - time.monotonic()) if waits else None
            try:
                event, task = self._scheduler_events.get(timeout=wait)
            except queue.Empty:
                continue
            if event == "input":
                refilling = False
                if task is None:
                    input_complete = True
                else:
                    task._blocked_at_arrival = self.breaker.blocked()
                    pending.append(task)
            else:
                self._running.discard(task)
                if not getattr(task, "_translation_expired", False):
                    late = self.timeout and task._completed_at > task._queued_monotonic + self.timeout
                    if late or task._request_timed_out or getattr(task, "_deadline_short", False):
                        self.breaker.ignore(task)
                    else:
                        self.breaker.record(task, task._transport_failed)


class SerialTranslator(ParallelTranslator):
    def __init__(self, llm_client, timeout, retry_if_translation_fails):
        super().__init__(llm_client, timeout, retry_if_translation_fails, max_concurrency=1)
