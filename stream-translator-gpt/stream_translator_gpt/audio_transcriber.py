import os
import io
import sys
import queue
import re
import time
import math
import logging
import contextlib
import tempfile
import gc
import zlib
from abc import abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from scipy.io.wavfile import write as write_audio

import numpy as np

from . import filters
from .common import LatencyTrace, LatestPartialSlot, ObservableTaskQueue, TranslationTask, SAMPLE_RATE, LoopWorkerBase, sec2str, ApiKeyPool, ERROR, INFO, WARNING
from .torch_setup import disable_nnpack
from .asr_postprocessor import (
    ASRTermCorrector,
    asr_drops,
    configure_asr_correction_learning,
    configure_asr_correction_logging,
    log_asr_correction,
    CandidateLearningWorker,
)
from . import gemini_asr
from .qwen3_asr_postprocess import normalize_chinese_script, strip_qwen3_asr_markers

ADJACENT_DUPLICATE_MAX_GAP_SECONDS = 4.0

# Upstream fe27308. Set to "0" (or false/off/no) to compare against the unfiltered context.
FILTER_CONTEXT_SYMBOLS = os.environ.get("STREAM_TRANSLATOR_CONTEXT_SYMBOL_FILTER", "1").strip().lower() not in {
    "0", "false", "off", "no"}


def compression_ratio(text: str) -> float:
    encoded = text.encode('utf-8')
    return len(encoded) / len(zlib.compress(encoded)) if encoded else 0.0


def _filter_text(text: str, whisper_filters: str | None):
    if whisper_filters is None or whisper_filters.strip().lower() in ('', 'none'):
        return text
    filter_name_list = [name.strip() for name in whisper_filters.split(',') if name.strip()]
    for filter_name in filter_name_list:
        filter = getattr(filters, filter_name)
        if not filter:
            raise Exception('Unknown filter: %s' % filter_name)
        text = filter(text)
    return text


def _apply_hf_proxy(proxy: str):
    try:
        import huggingface_hub
        session = huggingface_hub.utils.get_session()
        session.proxies = {'http': proxy, 'https': proxy}
    except Exception:
        pass


def _resolve_modelscope_repo_path(repo_id: str) -> str:
    """Prefer a portable local ModelScope cache before allowing FunASR to download."""
    model = (repo_id or '').strip()
    if not model:
        return model

    expanded = Path(os.path.expandvars(os.path.expanduser(model)))
    if expanded.exists():
        return str(expanded.resolve())

    if '/' not in model:
        return model

    namespace, name = model.split('/', 1)
    candidates: list[Path] = []

    modelscope_cache = os.environ.get('MODELSCOPE_CACHE')
    if modelscope_cache:
        cache_root = Path(os.path.expandvars(os.path.expanduser(modelscope_cache)))
        candidates.append(cache_root / 'models' / namespace / name)
        candidates.append(cache_root / namespace / name)

    cwd = Path.cwd()
    candidates.extend([
        cwd / 'models' / 'huggingface' / 'modelscope' / 'models' / namespace / name,
        cwd / 'models' / 'huggingface' / 'modelscope' / namespace / name,
        cwd / 'models' / name,
    ])

    for candidate in candidates:
        if candidate.exists() and candidate.is_dir():
            return str(candidate.resolve())

    return model


def _normalize_duplicate_text(text: str) -> str:
    return re.sub(r'[\W_]+', '', text or '', flags=re.UNICODE).casefold()


def _is_consecutive_duplicate(previous_text: str, current_text: str) -> bool:
    previous = _normalize_duplicate_text(previous_text)
    current = _normalize_duplicate_text(current_text)
    return len(current) >= 6 and current == previous


_INMEMORY_AUDIO_FALLBACK_EXCEPTIONS = (
    TypeError,
    ValueError,
    AttributeError,
    FileNotFoundError,
    OSError,
)


def _prepare_inmemory_audio(audio: np.array) -> np.ndarray:
    samples = np.asarray(audio, dtype=np.float32)
    if samples.ndim > 1:
        samples = samples.reshape(-1)
    elif samples.ndim == 0:
        samples = samples.reshape(1)
    samples = np.nan_to_num(samples, nan=0.0, posinf=0.0, neginf=0.0)
    samples = np.clip(samples, -1.0, 1.0)
    return np.ascontiguousarray(samples, dtype=np.float32)


_INMEMORY_AUDIO_DENY_PATTERNS = (
    'out of memory',
    'cuda',
    'cudnn',
    'disk full',
    'no space',
    'permission',
    'tokenizer',
    'tensor shape',
    'has no attribute',
)
_INMEMORY_AUDIO_ALLOW_PATTERNS = (
    'path',
    'pathlike',
    'fspath',
    'ndarray',
    'str, bytes',
    'string',
    'filename',
    'audio_file',
    'wav',
    'stat:',
    'not supported',
    'unsupported',
)


def _should_fallback_inmemory_audio(exc: BaseException) -> bool:
    if not isinstance(exc, _INMEMORY_AUDIO_FALLBACK_EXCEPTIONS):
        return False
    message = str(exc).lower()
    if any(pattern in message for pattern in _INMEMORY_AUDIO_DENY_PATTERNS):
        return False
    return any(pattern in message for pattern in _INMEMORY_AUDIO_ALLOW_PATTERNS)


@dataclass
class _DecodeTrace(LatencyTrace):
    """Keep decode timing optional for engines that only report total ASR time."""
    asr_decode_ms: float = 0.0


class AudioTranscriber(LoopWorkerBase):

    suppress_consecutive_duplicates = False
    partial_slot = None
    on_partial_transcript = None
    on_partial_cancel = None
    partial_poll_interval = 0.02

    def __init__(self, whisper_filters: str = None, print_result: bool = False, output_timestamps: bool = False,
                 disable_transcription_context: bool = False, transcription_initial_prompt: str = None,
                 transcription_filters: str = None, asr_corrections_enabled: bool = False,
                 asr_correction_rules: str = None, asr_corrections_case_sensitive: bool = False,
                 asr_correction_log_enabled: bool = False, asr_engine: str | None = None,
                 asr_model: str | None = None, asr_correction_learning_enabled: bool = False,
                 asr_output_language: str | None = None):
        self.whisper_filters = whisper_filters if whisper_filters is not None else transcription_filters
        self._last_emitted_end_time: float | None = None
        self.print_result = print_result
        self.output_timestamps = output_timestamps
        self.disable_transcription_context = disable_transcription_context
        self.transcription_initial_prompt = transcription_initial_prompt
        self.asr_correction_log_enabled = bool(asr_correction_log_enabled)
        self.asr_engine = asr_engine or self.__class__.__name__
        self.asr_model = asr_model
        self.asr_output_language = asr_output_language
        self._script_conversion_warned = False
        self.asr_correction_learning_enabled = bool(asr_correction_learning_enabled)
        configure_asr_correction_logging(self.asr_correction_log_enabled)
        self.term_corrector = ASRTermCorrector(
            asr_correction_rules if asr_corrections_enabled else None,
            case_sensitive=asr_corrections_case_sensitive,
        )
        configure_asr_correction_learning(
            self.asr_correction_learning_enabled,
        )

        self.constant_prompt = re.sub(r',\s*', ', ',
                                      transcription_initial_prompt) if transcription_initial_prompt else ""
        if self.constant_prompt and not self.constant_prompt.strip().endswith(','):
            self.constant_prompt += ','

    @abstractmethod
    def transcribe(self, audio: np.array, initial_prompt: str = None) -> tuple[str, list | None]:
        """Returns (text, tokens). tokens can be None if not available."""
        pass

    def _transcribe_task(self, task: TranslationTask, initial_prompt):
        if isinstance(self, Qwen3ASRTranscriber) and task.speech_rms is not None:
            return self.transcribe(task.audio, initial_prompt=initial_prompt, speech_rms=task.speech_rms)
        return self.transcribe(task.audio, initial_prompt=initial_prompt)

    def reset_context(self):
        self._last_emitted_end_time = None
        self._reset_model_context()

    def _reset_model_context(self):
        """Override in subclass to reset model context when repetition is detected."""
        pass

    def prepare_for_reuse(self):
        """Reset per-run state before reusing a preloaded transcriber."""
        self.reset_context()

    def loop(self, input_queue: queue.SimpleQueue[TranslationTask], output_queue: queue.SimpleQueue[TranslationTask]):
        learner = CandidateLearningWorker(self.term_corrector) if self.asr_correction_learning_enabled else None
        try:
            self._transcribe_loop(input_queue, output_queue, learner)
        finally:
            if learner is not None:
                learner.close()
            asr_drops.flush()

    def _cancel_partial(self, segment_id: int | None) -> None:
        if segment_id is None:
            return
        if self.partial_slot is not None:
            self.partial_slot.invalidate(segment_id)
        if self.on_partial_cancel is not None:
            try:
                self.on_partial_cancel(segment_id)
            except Exception:
                pass

    def _process_partial_job(self, job, input_queue) -> None:
        slot = self.partial_slot
        if slot is None or self.on_partial_transcript is None:
            return
        decode_partial = getattr(self, "transcribe_partial", None)
        if not callable(decode_partial):
            return
        if not slot.is_fresh(job.segment_id, job.generation) or not input_queue.empty():
            return
        try:
            decode_start = time.perf_counter()
            text = decode_partial(job.audio)
            decode_ms = (time.perf_counter() - decode_start) * 1000.0
            record_fn = getattr(slot, "record_decode_ms", None)
            if callable(record_fn):
                new_mode = record_fn(decode_ms)
                if new_mode == LatestPartialSlot.MODE_ONESHOT:
                    print(
                        f'{INFO}Early partial ASR auto-throttled to one-shot mode '
                        f'(partial decode {decode_ms:.0f} ms).',
                        file=sys.stderr, flush=True,
                    )
                elif new_mode == LatestPartialSlot.MODE_PAUSED:
                    print(
                        f'{INFO}Early partial ASR auto-paused for this session to protect final latency '
                        f'(partial decode {decode_ms:.0f} ms).',
                        file=sys.stderr, flush=True,
                    )
            if not text:
                return
            text = normalize_chinese_script(text, self.asr_output_language)
            text = _filter_text(text, self.whisper_filters).strip()
            if not text:
                return
            text, _ = self.term_corrector.apply_with_details(text)
            text = text.strip()
            if not text:
                return
        except Exception:
            # Partial decode failures must never terminate the primary ASR worker.
            return
        if not slot.is_fresh(job.segment_id, job.generation):
            return
        try:
            self.on_partial_transcript(job.segment_id, text)
        except Exception:
            pass

    def _transcribe_loop(self, input_queue, output_queue, learner):
        activity = input_queue if isinstance(input_queue, ObservableTaskQueue) else None
        previous_text = ""
        previous_transcript = ""
        reset_pending = False

        while True:
            if self.partial_slot is not None:
                try:
                    task = input_queue.get(timeout=self.partial_poll_interval)
                except queue.Empty:
                    job = self.partial_slot.take_latest()
                    if job is not None:
                        self._process_partial_job(job, input_queue)
                    continue
            else:
                task = input_queue.get()
            if task is None:
                if self.partial_slot is not None:
                    self.partial_slot.clear()
                output_queue.put(None)
                break
            if self.partial_slot is not None:
                self.partial_slot.invalidate(task.segment_id)
            try:
                if hasattr(input_queue, "snapshot"):
                    queue_snapshot = input_queue.snapshot()
                    current_audio_seconds = len(task.audio) / SAMPLE_RATE
                    current_wait_ms = max(0.0, time.perf_counter() - task.created_at_monotonic) * 1000
                    task.latency_trace.asr_queue_depth = int(queue_snapshot["depth"]) + 1
                    task.latency_trace.asr_queue_audio_seconds = float(queue_snapshot["audio_seconds"]) + current_audio_seconds
                    task.latency_trace.asr_queue_oldest_wait_ms = max(
                        float(queue_snapshot["oldest_wait_ms"]), current_wait_ms
                    )

                if task.reset_context:
                    reset_pending = True
                    previous_text = ""
                    previous_transcript = ""
                    self.reset_context()

                dynamic_context = previous_text if not self.disable_transcription_context else ""
                if FILTER_CONTEXT_SYMBOLS:
                    dynamic_context = filters.symbol_filter(dynamic_context)

                if self.constant_prompt:
                    limit = 500 - len(self.constant_prompt) - 1
                    if len(dynamic_context) > limit:
                        if limit > 0:
                            dynamic_context = dynamic_context[-limit:]
                        else:
                            dynamic_context = ""

                initial_prompt = f"{self.constant_prompt} {dynamic_context}".strip()
                if not initial_prompt:
                    initial_prompt = None

                asr_started_at = time.perf_counter()
                task.latency_trace.asr_started_at = asr_started_at
                if task.latency_trace.asr_queued_at is not None:
                    task.latency_trace.asr_queue_accumulated_ms = (
                        asr_started_at - task.latency_trace.asr_queued_at
                    ) * 1000
                self._drop_reason = "empty_after_filter"
                text, tokens = self._transcribe_task(task, initial_prompt)
                task.audio = None
                if getattr(self, "_decode_ms", None) is not None:
                    task.latency_trace = _DecodeTrace(
                        **{**vars(task.latency_trace), "asr_decode_ms": self._decode_ms}
                    )
                drop_reason = self._drop_reason
                try:
                    text = normalize_chinese_script(text, self.asr_output_language)
                except Exception as exc:
                    # Never emit text in the wrong script when conversion fails.
                    text = ""
                    drop_reason = "script_conversion"
                    if not self._script_conversion_warned:
                        self._script_conversion_warned = True
                        print(f'{WARNING}ASR script conversion failed; output cleared: {exc}',
                              file=sys.stderr, flush=True)
                task.latency_trace.asr_finished_at = time.perf_counter()
                task.asr_latency_ms = (task.latency_trace.asr_finished_at - asr_started_at) * 1000
                task.latency_trace.asr_inference_accumulated_ms = task.asr_latency_ms

                if text and self.constant_prompt and text.strip().rstrip(',') == self.constant_prompt.strip().rstrip(','):
                    drop_reason = "echo"
                    text = ""

                # Repetition detection: reset context if compression ratio too high OR token diversity too low
                is_repetitive = False
                if len(text) > 10:
                    zlib_ratio = compression_ratio(text)
                    if tokens:
                        unique_ratio = len(set(tokens)) / len(tokens)
                    else:
                        # Fallback to character-level unique ratio for models like Qwen3-ASR that don't return tokens
                        # We extract alphanumeric characters to avoid punctuation/space bias
                        clean_text = "".join(c for c in text if c.isalnum())
                        unique_ratio = len(set(clean_text)) / len(clean_text) if clean_text else 1.0

                    if zlib_ratio > 2.0 or unique_ratio < 0.4:
                        self._reset_model_context()
                        is_repetitive = True

                task.raw_transcript = _filter_text(text, self.whisper_filters).strip()
                if self.suppress_consecutive_duplicates:
                    times = task.time_range
                    if (times and len(times) == 2 and all(isinstance(t, (int, float)) and math.isfinite(t) for t in times)
                            and times[0] <= times[1]):
                        start, end = times
                    else:
                        start = end = time.monotonic()
                if (self.suppress_consecutive_duplicates and self._last_emitted_end_time is not None and
                        0 <= start - self._last_emitted_end_time <= ADJACENT_DUPLICATE_MAX_GAP_SECONDS and
                        _is_consecutive_duplicate(previous_transcript, task.raw_transcript)):
                    self._reset_model_context()
                    self._last_emitted_end_time = end
                    previous_text = ""
                    asr_drops.record("repeat")
                    self._cancel_partial(task.segment_id)
                    continue
                task.transcript, correction_matches = self.term_corrector.apply_with_details(
                    task.raw_transcript
                )
                task.transcript = task.transcript.strip()
                if correction_matches and self.asr_correction_log_enabled:
                    log_asr_correction({
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "event": "correction_applied",
                        "segment_id": task.segment_id,
                        "time_range": list(task.time_range),
                        "asr_engine": self.asr_engine,
                        "asr_model": self.asr_model,
                        "language": getattr(self, "language", None),
                        "raw_transcript": task.raw_transcript,
                        "corrected_transcript": task.transcript,
                        "matches": correction_matches,
                    })
                if learner is not None:
                    learner.submit(
                        task.raw_transcript,
                        segment_id=task.segment_id,
                        time_range=task.time_range,
                        asr_engine=self.asr_engine,
                        asr_model=self.asr_model,
                        language=getattr(self, "language", None),
                    )
                if not task.transcript:
                    asr_drops.record(drop_reason)
                    self._cancel_partial(task.segment_id)
                    continue
                task.reset_context = reset_pending
                reset_pending = False
                if self.suppress_consecutive_duplicates:
                    self._last_emitted_end_time = end
                previous_transcript = task.raw_transcript
                previous_text = "" if is_repetitive else task.transcript
                if self.print_result:
                    if self.output_timestamps:
                        timestamp_text = f'{sec2str(task.time_range[0])} --> {sec2str(task.time_range[1])}'
                        print(timestamp_text + ' ' + task.transcript, flush=True)
                    else:
                        print(task.transcript, flush=True)
                output_queue.put(task)
            finally:
                if activity is not None:
                    activity.finish_asr()


class OpenaiWhisper(AudioTranscriber):

    def __init__(self, model: str, language: str, **kwargs) -> None:
        super().__init__(**kwargs)
        disable_nnpack()
        import whisper

        print(f'{INFO}Loading Whisper model: {model}')
        self.model = whisper.load_model(model)
        self.language = language

    def transcribe(self, audio: np.array, initial_prompt: str = None) -> tuple[str, list | None]:
        result = self.model.transcribe(audio,
                                       without_timestamps=True,
                                       language=self.language,
                                       initial_prompt=initial_prompt)
        text = result.get('text', '')
        tokens = []
        for segment in result.get('segments', []):
            tokens.extend(segment.get('tokens', []))
        return text, tokens if tokens else None


class RemoteOpenaiTranscriber(AudioTranscriber):

    DEFAULT_BASE_URL = 'https://api.openai.com/v1'

    def __init__(self, model: str, language: str, proxy: str = None, api_key: str = None, base_url: str = None, **kwargs) -> None:
        super().__init__(**kwargs)
        print(f'{INFO}Using {model} API as transcription engine.')
        self.model = model
        self.language = language
        self.proxy = proxy
        raw_keys = [k.strip() for k in str(api_key).split(',') if k.strip()] if api_key else []
        self._api_keys = raw_keys
        self._api_key_index = 0
        self.api_key = raw_keys[0] if len(raw_keys) == 1 else (api_key or None)
        # Explicitly pin transcription endpoint so translation's OPENAI_BASE_URL
        # (e.g. local llama.cpp or third-party proxy) never leaks the transcription key.
        self.base_url = (base_url or self.DEFAULT_BASE_URL).strip()
        self._openai_client = None
        self._client_key = None

    def _next_api_key(self) -> str | None:
        if self._api_keys:
            key = self._api_keys[self._api_key_index % len(self._api_keys)]
            self._api_key_index += 1
            return key
        ApiKeyPool.use_openai_api()
        return os.environ.get('OPENAI_API_KEY')

    def close(self) -> None:
        if self._openai_client is not None:
            self._openai_client.close()
            self._openai_client = None
            self._client_key = None

    def transcribe(self, audio: np.array, initial_prompt: str = None) -> tuple[str, list | None]:
        from openai import OpenAI
        import httpx

        # Create an in-memory buffer
        audio_buffer = io.BytesIO()
        audio_buffer.name = 'audio.wav'
        write_audio(audio_buffer, SAMPLE_RATE, audio)
        audio_buffer.seek(0)

        call_args = {
            'model': self.model,
            'file': audio_buffer,
            'language': self.language,
        }
        if initial_prompt:
            call_args['prompt'] = initial_prompt

        key = self._next_api_key()
        if self._openai_client is None or self._client_key != key:
            self.close()
            http_client = httpx.Client(proxy=self.proxy)
            try:
                self._openai_client = OpenAI(api_key=key, base_url=self.base_url, http_client=http_client)
            except Exception:
                http_client.close()
                raise
            self._client_key = key
        result = self._openai_client.audio.transcriptions.create(**call_args).text
        return result, None


def _gemini_transcript(text):
    text = (text or '').strip()
    remainder = re.sub(r'\[[^\]]*\]|\([^)]*\)|【[^】]*】|（[^）]*）', '', text)
    if not any(ch.isalnum() for ch in remainder):
        return ''

    return text


class GeminiTranscriber(AudioTranscriber):
    def __init__(self, model='gemini-transcribe-1', language='auto', proxy=None,
                 api_key=None, base_url=None, vocabulary=None, **kwargs):
        kwargs.setdefault('asr_output_language', language)
        kwargs.setdefault('asr_engine', 'gemini-api')
        kwargs.setdefault('asr_model', model)
        super().__init__(**kwargs)
        self.model = model
        self.language = (language or '').strip()
        self.proxy = proxy
        self.base_url = (base_url or '').strip()
        self._keys = [key.strip() for key in (api_key or '').split(',') if key.strip()]
        self._index = 0
        self._clients = {}
        self.vocabulary = gemini_asr.parse_vocabulary(vocabulary)
        self._last_warning = {}

    def loop(self, input_queue, output_queue):
        try:
            super().loop(input_queue, output_queue)
        finally:
            self.close()

    def close(self):
        for client in self._clients.values():
            with contextlib.suppress(Exception):
                client.close()
        self._clients.clear()

    def transcribe(self, audio, initial_prompt=None):
        try:
            identity = (self.base_url, self.proxy)
            if identity not in self._clients:
                self._clients[identity] = gemini_asr.GeminiClient(*identity)
            key = self._keys[self._index] if self._keys else ""
            if self._keys:
                self._index = (self._index + 1) % len(self._keys)
            pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2")
            text = self._clients[identity].transcribe(
                self.model, key, gemini_asr.wav_bytes(pcm.tobytes(), SAMPLE_RATE),
                self.language, self.vocabulary)
            return _gemini_transcript(text), None
        except Exception as exc:
            error = gemini_asr.asr_error(exc)
            now = time.monotonic()
            interval = 30 if error.category == "quota" else 60
            if now - self._last_warning.get(error.category, -math.inf) >= interval:
                self._last_warning[error.category] = now
                print(f"{WARNING if error.warning else ERROR}{error}", flush=True)
            self._drop_reason = "gemini_error"
            return "", None


class HFTranscriber(AudioTranscriber):

    def __init__(self, model: str, language: str, proxy: str = None, **kwargs) -> None:
        super().__init__(**kwargs)
        disable_nnpack()
        from transformers import pipeline

        if proxy:
            _apply_hf_proxy(proxy)

        if not os.path.exists(model):
            try:
                from huggingface_hub import model_info
                info = model_info(model)
                tag = info.pipeline_tag
                if tag and tag != 'automatic-speech-recognition':
                    raise ValueError(
                        f'Model "{model}" has pipeline_tag="{tag}", not "automatic-speech-recognition". '
                        f'It is not compatible with --use_hf_asr. '
                        f'Please choose a model with pipeline_tag="automatic-speech-recognition" on HuggingFace Hub.')
            except ImportError:
                pass

        print(f'{INFO}Loading HuggingFace ASR model: {model}')
        self.language = language
        self.pipe = pipeline('automatic-speech-recognition', model=model, device_map='auto')

    def transcribe(self, audio: np.array, initial_prompt: str = None) -> tuple[str, list | None]:
        generate_kwargs = {}
        if self.language:
            generate_kwargs['language'] = self.language
        result = self.pipe(
            {
                'array': audio,
                'sampling_rate': SAMPLE_RATE
            },
            generate_kwargs=generate_kwargs,
        )
        return result['text'], None


class NemoASRTranscriber(AudioTranscriber):

    DEFAULT_MODEL = "nvidia/parakeet-tdt-0.6b-v3"
    _prefer_inmemory_audio: bool = True

    def __init__(self, model: str = DEFAULT_MODEL, language: str = 'auto',
                 device: str = 'auto', decoding: str = 'tdt', dtype: str = 'bfloat16',
                 runtime_profile: str = 'cuda', proxy: str = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self._prefer_inmemory_audio = True
        if str(runtime_profile or 'cuda').lower() != 'cuda':
            raise RuntimeError('NVIDIA Parakeet is only enabled for the CUDA runtime profile.')
        self.model_id = model or self.DEFAULT_MODEL
        if self.model_id != self.DEFAULT_MODEL:
            raise ValueError(f'Unsupported NVIDIA Parakeet model: {self.model_id}')
        self.language = 'auto'
        self.decoding = self._normalize_decoding(decoding)
        if proxy:
            _apply_hf_proxy(proxy)

        os.environ.setdefault('MPLCONFIGDIR', str(Path(tempfile.gettempdir()) / 'stream-translator-matplotlib'))
        try:
            import torch
            disable_nnpack(torch)
            from nemo.collections.asr.models import ASRModel
        except ImportError as exc:
            raise ImportError(
                'NVIDIA Parakeet support requires NVIDIA NeMo. Install the CUDA Parakeet extra before using '
                '--use_nemo_asr, for example: pip install -r app/requirements_cuda_parakeet.txt'
            ) from exc

        self.device = self._resolve_device(torch, device)
        self.dtype_name, self.torch_dtype = self._resolve_dtype(torch, dtype, self.device)
        model_path = self._resolve_nemo_model_path(self.model_id)
        if model_path:
            self.model = self._quiet_call(ASRModel.restore_from, restore_path=str(model_path), map_location=self.device)
        else:
            self.model = self._quiet_call(ASRModel.from_pretrained, model_name=self.model_id, map_location=self.device)
        self._configure_decoder()
        if self.torch_dtype is not None:
            self.model = self.model.to(device=self.device, dtype=self.torch_dtype)
        else:
            self.model = self.model.to(self.device)
        self.model.eval()
        gc.collect()
        torch.cuda.empty_cache()
        torch.cuda.reset_peak_memory_stats()
        print(f'{INFO}NVIDIA Parakeet model loaded: {self.model_id} on {self.device} '
              f'language={self.language} decoder={self.decoding} dtype={self.dtype_name}')
        self._print_memory_diagnostics(torch)

    def transcribe(self, audio: np.array, initial_prompt: str = None) -> tuple[str, list | None]:
        fallback_exc = None
        if getattr(self, '_prefer_inmemory_audio', True):
            samples = _prepare_inmemory_audio(audio)
            try:
                result = self._transcribe_input(samples)
            except _INMEMORY_AUDIO_FALLBACK_EXCEPTIONS as exc:
                if not _should_fallback_inmemory_audio(exc):
                    raise
                fallback_exc = exc
            else:
                return self._extract_text(result), None

        wav_path = self._write_temp_wav(audio)
        try:
            result = self._transcribe_file(wav_path)
        finally:
            try:
                wav_path.unlink()
            except OSError:
                pass
        if fallback_exc is not None:
            self._prefer_inmemory_audio = False
            print(
                f'{WARNING}NVIDIA Parakeet in-memory ndarray input unavailable '
                f'({type(fallback_exc).__name__}); falling back to temp WAV.',
                file=sys.stderr, flush=True,
            )
        return self._extract_text(result), None

    def _transcribe_input(self, audio_input: Any):
        if self.torch_dtype is None:
            return self._quiet_call(
                self.model.transcribe,
                [audio_input],
                batch_size=1,
                return_hypotheses=False,
            )

        import torch

        with torch.inference_mode(), torch.autocast(device_type='cuda', dtype=self.torch_dtype):
            return self._quiet_call(
                self.model.transcribe,
                [audio_input],
                batch_size=1,
                return_hypotheses=False,
            )

    def _transcribe_file(self, wav_path: Path):
        return self._transcribe_input(str(wav_path))

    @staticmethod
    def _normalize_decoding(decoding: str | None) -> str:
        normalized = str(decoding or 'tdt').strip().lower()
        aliases = {'rnnt': 'tdt', 'transducer': 'tdt'}
        normalized = aliases.get(normalized, normalized)
        if normalized != 'tdt':
            raise ValueError('Parakeet v3 requires TDT decoding.')
        return normalized

    def _configure_decoder(self) -> None:
        change_decoding_strategy = getattr(self.model, 'change_decoding_strategy', None)
        if not callable(change_decoding_strategy):
            raise RuntimeError(f'{self.model_id} does not expose decoder configuration.')
        kwargs = {"verbose": False}
        if self.decoding == 'tdt' and self.torch_dtype is not None:
            from copy import deepcopy
            from omegaconf import OmegaConf, open_dict

            decoding_cfg = deepcopy(self.model.cfg.decoding)
            # NeMo's CUDA graph path disables autocast, but transcription can
            # supply FP32 encoder output to our BF16/FP16 joint weights.
            # Keep low-precision weights and use the autocast-aware torch path.
            with open_dict(decoding_cfg):
                OmegaConf.update(decoding_cfg, 'greedy.use_cuda_graph_decoder', False, force_add=True)
            kwargs['decoding_cfg'] = decoding_cfg
        self._quiet_call(change_decoding_strategy, **kwargs)

    @staticmethod
    def _resolve_device(torch_module: Any, device: str | None) -> str:
        requested = str(device or 'auto').strip().lower()
        if requested in {'auto', ''}:
            if torch_module.cuda.is_available():
                return 'cuda:0'
            raise RuntimeError('NVIDIA Parakeet requires an available CUDA GPU.')
        if requested == 'cuda':
            requested = 'cuda:0'
        if not requested.startswith('cuda'):
            raise RuntimeError('NVIDIA Parakeet requires a CUDA device.')
        if not torch_module.cuda.is_available():
            raise RuntimeError('NVIDIA Parakeet requires an available CUDA GPU.')
        return requested

    @staticmethod
    def _resolve_dtype(torch_module: Any, dtype: str | None, device: str) -> tuple[str, Any | None]:
        requested = str(dtype or 'bfloat16').strip().lower()
        aliases = {
            'auto': 'bfloat16',
            'bf16': 'bfloat16',
            'fp16': 'float16',
            'half': 'float16',
            'fp32': 'float32',
            'full': 'float32',
            'none': 'float32',
        }
        requested = aliases.get(requested, requested)
        if requested in {'float32', '32'}:
            return 'float32', None
        if requested == 'bfloat16':
            is_supported = getattr(torch_module.cuda, 'is_bf16_supported', lambda: False)
            if callable(is_supported) and is_supported():
                return 'bfloat16', torch_module.bfloat16
            print(f'{WARNING}NVIDIA Parakeet requested bfloat16, but this CUDA device does not report BF16 support; falling back to float16.')
            return 'float16', torch_module.float16
        if requested in {'float16', '16'}:
            return 'float16', torch_module.float16
        raise ValueError('NVIDIA Parakeet dtype must be auto, bfloat16, float16, or float32.')

    @classmethod
    def _resolve_nemo_model_path(cls, model_id: str) -> Path | None:
        path = Path(str(model_id)).expanduser()
        if path.suffix.lower() == '.nemo':
            if not path.exists():
                raise FileNotFoundError(f'NVIDIA Parakeet .nemo file not found: {path}')
            return path
        return None

    def _print_memory_diagnostics(self, torch_module: Any) -> None:
        try:
            dtype_counts: dict[str, int] = {}
            dtype_bytes: dict[str, int] = {}
            buffer_counts: dict[str, int] = {}
            buffer_bytes: dict[str, int] = {}
            total_params = 0
            for param in self.model.parameters():
                count = int(param.numel())
                dtype = str(param.dtype).replace('torch.', '')
                dtype_counts[dtype] = dtype_counts.get(dtype, 0) + count
                dtype_bytes[dtype] = dtype_bytes.get(dtype, 0) + count * int(param.element_size())
                total_params += count
            total_buffers = 0
            for buffer in self.model.buffers():
                count = int(buffer.numel())
                dtype = str(buffer.dtype).replace('torch.', '')
                buffer_counts[dtype] = buffer_counts.get(dtype, 0) + count
                buffer_bytes[dtype] = buffer_bytes.get(dtype, 0) + count * int(buffer.element_size())
                total_buffers += count
            dtype_summary = ', '.join(
                f'{dtype}:{count / 1_000_000_000:.3f}B/{dtype_bytes[dtype] / (1024 ** 3):.2f}GiB'
                for dtype, count in sorted(dtype_counts.items())
            )
            buffer_summary = ', '.join(
                f'{dtype}:{count / 1_000_000_000:.3f}B/{buffer_bytes[dtype] / (1024 ** 3):.2f}GiB'
                for dtype, count in sorted(buffer_counts.items())
            ) or 'none'
            allocated = torch_module.cuda.memory_allocated() / (1024 ** 3)
            reserved = torch_module.cuda.memory_reserved() / (1024 ** 3)
            max_allocated = torch_module.cuda.max_memory_allocated() / (1024 ** 3)
            print(
                f'{INFO}NVIDIA Parakeet memory: params={total_params / 1_000_000_000:.3f}B '
                f'[{dtype_summary}], buffers={total_buffers / 1_000_000_000:.3f}B [{buffer_summary}], cuda_allocated={allocated:.2f}GiB, '
                f'cuda_reserved={reserved:.2f}GiB, cuda_max_allocated={max_allocated:.2f}GiB'
            )
        except Exception as exc:
            print(f'{WARNING}NVIDIA Parakeet memory diagnostics failed: {exc}')

    @staticmethod
    def _write_temp_wav(audio: np.array) -> Path:
        samples = _prepare_inmemory_audio(audio)
        pcm = (samples * 32767.0).astype(np.int16)
        tmp = tempfile.NamedTemporaryFile(prefix='nvidia-parakeet-', suffix='.wav', delete=False)
        tmp_path = Path(tmp.name)
        tmp.close()
        write_audio(str(tmp_path), SAMPLE_RATE, pcm)
        return tmp_path

    @classmethod
    def _extract_text(cls, result: Any) -> str:
        if isinstance(result, list):
            if not result:
                return ''
            return cls._extract_text(result[0])
        if isinstance(result, tuple):
            return cls._extract_text(result[0] if result else '')
        if hasattr(result, 'text'):
            return str(result.text or '').strip()
        return str(result or '').strip()

    @staticmethod
    def _quiet_call(func, *args, **kwargs):
        stdout_buffer = io.StringIO()
        stderr_buffer = io.StringIO()
        previous_disable_level = logging.root.manager.disable
        logging.disable(logging.CRITICAL)
        try:
            with contextlib.redirect_stdout(stdout_buffer), contextlib.redirect_stderr(stderr_buffer):
                return func(*args, **kwargs)
        finally:
            logging.disable(previous_disable_level)


class SenseVoiceTranscriber(AudioTranscriber):

    TAG_RE = re.compile(r"<\|[^|>]+?\|>")
    _prefer_inmemory_audio: bool = True

    def __init__(self, model: str = 'iic/SenseVoiceSmall', language: str = 'auto',
                 device: str = 'cpu', proxy: str = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self._prefer_inmemory_audio = True
        if proxy:
            _apply_hf_proxy(proxy)
        try:
            disable_nnpack()
            from funasr import AutoModel
        except ImportError as exc:
            raise ImportError(
                'SenseVoice support requires FunASR. Install the SenseVoice runtime extra before using --use_sensevoice_asr.'
            ) from exc

        self.language = self._normalize_language(language)
        self.device = device or 'cpu'
        self.model_id = model or 'iic/SenseVoiceSmall'
        self.model_path = _resolve_modelscope_repo_path(self.model_id)
        self.model = self._quiet_call(
            AutoModel,
            model=self.model_path,
            trust_remote_code=True,
            device=self.device,
            disable_update=True,
        )

    def _generate_input(self, audio_input: Any):
        return self._quiet_call(
            self.model.generate,
            input=audio_input,
            cache={},
            language=self.language,
            use_itn=True,
            batch_size_s=60,
            merge_vad=True,
            merge_length_s=15,
        )

    def transcribe(self, audio: np.array, initial_prompt: str = None) -> tuple[str, list | None]:
        fallback_exc = None
        if getattr(self, '_prefer_inmemory_audio', True):
            samples = _prepare_inmemory_audio(audio)
            try:
                result = self._generate_input(samples)
            except _INMEMORY_AUDIO_FALLBACK_EXCEPTIONS as exc:
                if not _should_fallback_inmemory_audio(exc):
                    raise
                fallback_exc = exc
            else:
                return self._extract_text(result), None

        wav_path = self._write_temp_wav(audio)
        try:
            result = self._generate_input(str(wav_path))
        finally:
            try:
                wav_path.unlink()
            except OSError:
                pass
        if fallback_exc is not None:
            self._prefer_inmemory_audio = False
            print(
                f'{WARNING}SenseVoice in-memory ndarray input unavailable '
                f'({type(fallback_exc).__name__}); falling back to temp WAV.',
                file=sys.stderr, flush=True,
            )
        return self._extract_text(result), None

    @classmethod
    def _write_temp_wav(cls, audio: np.array) -> Path:
        samples = _prepare_inmemory_audio(audio)
        pcm = (samples * 32767.0).astype(np.int16)
        tmp = tempfile.NamedTemporaryFile(prefix='sensevoice-', suffix='.wav', delete=False)
        tmp_path = Path(tmp.name)
        tmp.close()
        write_audio(str(tmp_path), SAMPLE_RATE, pcm)
        return tmp_path

    @classmethod
    def _extract_text(cls, result: Any) -> str:
        if isinstance(result, list):
            return cls._clean_text(' '.join(cls._extract_text(item) for item in result))
        if isinstance(result, dict):
            return cls._clean_text(str(result.get('text') or result.get('sentence') or ''))
        return cls._clean_text(str(result or ''))

    @classmethod
    def _clean_text(cls, text: str) -> str:
        return cls.TAG_RE.sub('', text).strip()

    @staticmethod
    def _quiet_call(func, *args, **kwargs):
        stdout_buffer = io.StringIO()
        stderr_buffer = io.StringIO()
        previous_disable_level = logging.root.manager.disable
        logging.disable(logging.CRITICAL)
        try:
            with contextlib.redirect_stdout(stdout_buffer), contextlib.redirect_stderr(stderr_buffer):
                return func(*args, **kwargs)
        finally:
            logging.disable(previous_disable_level)

    @staticmethod
    def _normalize_language(language: str | None) -> str:
        normalized = str(language or 'auto').strip().lower()
        if normalized in {'', 'auto'}:
            return 'auto'
        if normalized in {'zh', 'zh-tw', 'zh-hant', 'zh-cn', 'zh-hans', 'chinese'}:
            return 'zh'
        if normalized in {'ja', 'japanese'}:
            return 'ja'
        if normalized in {'en', 'english'}:
            return 'en'
        if normalized in {'ko', 'korean'}:
            return 'ko'
        return normalized


def _load_qwen3_asr_model_class():
    # qwen_asr imports the forced aligner eagerly, but plain ASR does not need it.
    # Avoid importing nagisa/dynet here because some older CPUs hit SIGILL in dynet wheels.
    module_name = 'qwen_asr.inference.qwen3_forced_aligner'
    if module_name not in sys.modules:
        import types
        forced_aligner_stub = types.ModuleType(module_name)

        class Qwen3ForcedAligner:

            @classmethod
            def from_pretrained(cls, *args, **kwargs):
                raise RuntimeError('Qwen3 forced alignment is not available in this transcription backend.')

        forced_aligner_stub.Qwen3ForcedAligner = Qwen3ForcedAligner
        sys.modules[module_name] = forced_aligner_stub

    from qwen_asr import Qwen3ASRModel
    return Qwen3ASRModel


class _TransformersPadTokenLogFilter(logging.Filter):

    def filter(self, record):
        return 'Setting `pad_token_id` to `eos_token_id`' not in record.getMessage()


def _install_transformers_pad_token_log_filter():
    logger = logging.getLogger('transformers.generation.utils')
    if any(isinstance(filter_, _TransformersPadTokenLogFilter) for filter_ in logger.filters):
        return
    logger.addFilter(_TransformersPadTokenLogFilter())


def _parse_torch_cuda_arch(arch: str) -> tuple[int, int] | None:
    match = re.fullmatch(r'sm_(\d+)(\d)', arch)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


class Qwen3ASRTranscriber(AudioTranscriber):
    suppress_consecutive_duplicates = True

    LANGUAGE_NAMES = {
        'ar': 'Arabic',
        'cs': 'Czech',
        'da': 'Danish',
        'de': 'German',
        'el': 'Greek',
        'en': 'English',
        'es': 'Spanish',
        'fa': 'Persian',
        'fi': 'Finnish',
        'fil': 'Filipino',
        'fr': 'French',
        'hi': 'Hindi',
        'hu': 'Hungarian',
        'id': 'Indonesian',
        'it': 'Italian',
        'ja': 'Japanese',
        'ko': 'Korean',
        'mk': 'Macedonian',
        'ms': 'Malay',
        'nl': 'Dutch',
        'pl': 'Polish',
        'pt': 'Portuguese',
        'ro': 'Romanian',
        'ru': 'Russian',
        'sv': 'Swedish',
        'th': 'Thai',
        'tl': 'Filipino',
        'tr': 'Turkish',
        'vi': 'Vietnamese',
        'yue': 'Cantonese',
        'zh': 'Chinese',
        'zh-cn': 'Chinese',
        'zh-hans': 'Chinese',
        'zh-hant': 'Chinese',
        'zh-tw': 'Chinese',
    }
    SUPPORTED_LANGUAGE_NAMES = set(LANGUAGE_NAMES.values())

    def __init__(self, model: str, language: str, proxy: str = None, dtype: str = 'bfloat16',
                 device_map: str = 'auto', max_new_tokens: int = 128, quantization: str = 'none',
                 bnb_4bit_quant_type: str = 'nf4', bnb_4bit_use_double_quant: bool = False,
                 rms_threshold: float = 0.005, **kwargs) -> None:
        super().__init__(**kwargs)
        self.output_language = language

        try:
            import torch
            disable_nnpack(torch)
            Qwen3ASRModel = _load_qwen3_asr_model_class()
        except ImportError as e:
            raise ImportError(
                'Qwen3-ASR support requires the qwen_asr extra. Install it with: '
                'pip install "stream-translator-gpt[qwen_asr]"'
            ) from e

        if proxy:
            _apply_hf_proxy(proxy)

        self._validate_device_map(torch, device_map)

        dtype_obj = torch.bfloat16
        if dtype:
            dtype_obj = getattr(torch, dtype, None)
            if not isinstance(dtype_obj, torch.dtype):
                raise ValueError(f'Unsupported Qwen3-ASR dtype: {dtype}')

        # 檢測並啟用 SDPA / FlashAttention-2 加速
        attn_implementation = "sdpa"
        try:
            import flash_attn
            attn_implementation = "flash_attention_2"
            print(f'{INFO}FlashAttention-2 detected, using it for Qwen3-ASR')
        except ImportError:
            print(f'{INFO}Using PyTorch SDPA (Scaled Dot-Product Attention) for Qwen3-ASR')

        model_kwargs = {
            'dtype': dtype_obj,
            'device_map': device_map or 'auto',
            'max_new_tokens': max_new_tokens or 128,
            'max_inference_batch_size': 1,
            'num_beams': 1,
            'attn_implementation': attn_implementation,
        }

        # 處理 4-bit/8-bit 量化
        quantization = (quantization or 'none').strip().lower()
        if quantization in {'bnb_4bit', '4bit'} or kwargs.get('load_in_4bit', False):
            from transformers import BitsAndBytesConfig
            print(f'{INFO}Enabling 4-bit quantization (NF4) for Qwen3-ASR')
            bnb_config = BitsAndBytesConfig(
                load_in_4bit=True,
                bnb_4bit_quant_type=bnb_4bit_quant_type or 'nf4',
                bnb_4bit_compute_dtype=dtype_obj,
                bnb_4bit_use_double_quant=bool(bnb_4bit_use_double_quant),
            )
            model_kwargs['quantization_config'] = bnb_config
            model_kwargs.pop('dtype', None)
        elif quantization in {'bnb_8bit', '8bit'}:
            from transformers import BitsAndBytesConfig
            print(f'{INFO}Enabling 8-bit quantization for Qwen3-ASR')
            model_kwargs['quantization_config'] = BitsAndBytesConfig(load_in_8bit=True)
            model_kwargs.pop('dtype', None)

        print(f'{INFO}Loading Qwen3-ASR model: {model}')
        self.model = Qwen3ASRModel.from_pretrained(model, **model_kwargs)
        self._set_generation_pad_token_id()
        _install_transformers_pad_token_log_filter()

        self.language = self._normalize_language(language)
        self.rms_threshold = rms_threshold

    @classmethod
    def _normalize_language(cls, language: str | None) -> str | None:
        if language is None:
            return None
        language = str(language).strip()
        if not language or language.lower() == 'auto':
            return None

        language_key = language.lower().replace('_', '-')
        if language_key in cls.LANGUAGE_NAMES:
            return cls.LANGUAGE_NAMES[language_key]

        language_name = language[:1].upper() + language[1:].lower()
        if language_name in cls.SUPPORTED_LANGUAGE_NAMES:
            return language_name

        supported = ', '.join(sorted(cls.LANGUAGE_NAMES.keys()))
        raise ValueError(
            f'Qwen3-ASR does not support language "{language}". '
            f'Use "auto" or one of these language codes: {supported}.')

    @classmethod
    def _validate_device_map(cls, torch, device_map: str | None) -> None:
        device_map = str(device_map or 'auto').strip() or 'auto'
        if device_map == 'cpu':
            return
        if device_map == 'auto':
            if not torch.cuda.is_available() or cls._cuda_has_supported_device(torch):
                return
            raise RuntimeError(
                'Current PyTorch CUDA build does not support the available GPU(s) for Qwen3-ASR. '
                'Install a PyTorch build that supports your GPU compute capability, or explicitly use '
                '--qwen3_asr_device_map cpu.')
        if device_map.startswith('cuda'):
            if cls._cuda_has_supported_device(torch):
                return
            raise RuntimeError(
                'Current PyTorch CUDA build does not support the available GPU(s) for Qwen3-ASR. '
                'Install a PyTorch build that supports your GPU compute capability, or explicitly use '
                '--qwen3_asr_device_map cpu.')

    @staticmethod
    def _cuda_has_supported_device(torch) -> bool:
        if not torch.cuda.is_available():
            return False
        supported_caps = []
        for arch in torch.cuda.get_arch_list():
            capability = _parse_torch_cuda_arch(arch)
            if capability is not None:
                supported_caps.append(capability)
        if not supported_caps:
            return True
        min_cap = min(supported_caps)
        for index in range(torch.cuda.device_count()):
            if torch.cuda.get_device_capability(index) >= min_cap:
                return True
        return False

    def _set_generation_pad_token_id(self) -> None:
        hf_model = getattr(self.model, 'model', None)
        generation_config = getattr(hf_model, 'generation_config', None)
        model_config = getattr(hf_model, 'config', None)
        pad_token_id = getattr(generation_config, 'pad_token_id', None)
        if pad_token_id is None:
            pad_token_id = getattr(model_config, 'pad_token_id', None)
        if pad_token_id is None:
            pad_token_id = getattr(generation_config, 'eos_token_id', None)
            if pad_token_id is None:
                pad_token_id = getattr(model_config, 'eos_token_id', None)
            if isinstance(pad_token_id, (list, tuple)):
                pad_token_id = pad_token_id[0] if pad_token_id else None
            if pad_token_id is None:
                return

        if generation_config is not None:
            generation_config.pad_token_id = pad_token_id
        if model_config is not None:
            model_config.pad_token_id = pad_token_id
        self._wrap_generate_with_pad_token_id(hf_model, pad_token_id)

    @staticmethod
    def _wrap_generate_with_pad_token_id(hf_model, pad_token_id) -> None:
        if hf_model is None or getattr(hf_model, '_stream_translator_pad_token_wrapped', False):
            return
        original_generate = getattr(hf_model, 'generate', None)
        if original_generate is None:
            return

        def generate_with_pad_token_id(*args, **kwargs):
            kwargs.setdefault('pad_token_id', pad_token_id)
            return original_generate(*args, **kwargs)

        hf_model.generate = generate_with_pad_token_id
        hf_model._stream_translator_pad_token_wrapped = True

    def transcribe(self, audio: np.array, initial_prompt: str = None,
                   speech_rms: float | None = None) -> tuple[str, list | None]:
        self.context_echo_retries = getattr(self, 'context_echo_retries', 0)
        if self.rms_threshold > 0:
            rms = speech_rms if speech_rms is not None else float(np.sqrt(np.mean(np.square(audio, dtype=np.float32))))
            if rms < self.rms_threshold:
                self._drop_reason = "low_rms"
                return "", None

        def extract_text(results):
            result = results[0] if results else None
            if result is None:
                return ''
            if isinstance(result, dict):
                text = result.get('text', '')
            else:
                text = getattr(result, 'text', '')
            return strip_qwen3_asr_markers(text)

        results = self.model.transcribe(audio=(audio, SAMPLE_RATE), context=initial_prompt or '', language=self.language)
        text = extract_text(results)
        if initial_prompt and text:
            # An echo is the result copied out of the whole context (constant prompt plus the
            # previous transcript). A term of the constant prompt that the speaker really says
            # is contained in the constant part and is not an echo. Compare normalized text:
            # the loop builds f"{constant} {dynamic}".strip().
            normalized_text = re.sub(r"[\W_]+", "", text).casefold()
            normalized_prompt = re.sub(r"[\W_]+", "", initial_prompt).casefold()
            normalized_constant = re.sub(r"[\W_]+", "", self.constant_prompt or '').casefold()
            if (normalized_text and normalized_text in normalized_prompt
                    and normalized_text not in normalized_constant):
                # Drop the previous transcript context once to check a suspected echo.
                self.context_echo_retries += 1
                try:
                    retry_results = self.model.transcribe(
                        audio=(audio, SAMPLE_RATE), context=(self.constant_prompt or '').strip(),
                        language=self.language)
                    retry_text = extract_text(retry_results)
                except Exception as exc:
                    # The first result is most likely the echo: emit nothing rather than repeat it.
                    if not getattr(self, '_context_echo_retry_warned', False):
                        self._context_echo_retry_warned = True
                        print(f'{WARNING}Qwen3-ASR retry after a suspected context echo failed: {exc}',
                              file=sys.stderr, flush=True)
                    self._drop_reason = "context_echo_retry_error"
                    return '', None
                if re.sub(r"[\W_]+", "", retry_text).casefold() != normalized_text:
                    if not retry_text:
                        self._drop_reason = "context_echo_retry_empty"
                    text = retry_text
        return text, None
