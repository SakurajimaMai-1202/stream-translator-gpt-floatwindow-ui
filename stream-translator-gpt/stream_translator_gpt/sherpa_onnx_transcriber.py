"""Unified CPU ASR adapter backed by sherpa-onnx INT8 models."""

from __future__ import annotations

import logging
import math
import os
import time
import re
import unicodedata
from pathlib import Path
from typing import Any

import numpy as np

from .audio_transcriber import AudioTranscriber
from .cpu_asr_benchmark import _thread_count
from .common import INFO, SAMPLE_RATE, TranslationTask
from .qwen3_asr_postprocess import strip_qwen3_asr_markers
from .sherpa_onnx_models import get_sherpa_model_spec, resolve_sherpa_model_dir


_SIMPLIFIED_CHINESE_ONLY = frozenset("们这么吗呢对说还过时为个样乌你确实别听见让给从啊哪谁觉现开关")


def is_foreign_for_japanese(text: str) -> bool:
    """Detect likely foreign output for a Japanese transcription hint."""
    normalized = unicodedata.normalize("NFKC", text)
    if any("\u3040" <= char <= "\u30ff" for char in normalized):
        return False

    latin = sum("A" <= char <= "Z" or "a" <= char <= "z" for char in normalized)
    cjk = sum("\u4e00" <= char <= "\u9fff" for char in normalized)
    return (
        (latin >= 6 and latin >= cjk and len(re.findall(r"[A-Za-z]{2,}", normalized)) >= 2)
        or any(char in _SIMPLIFIED_CHINESE_ONLY for char in normalized)
    )


def _language_hint(language: str | None) -> str:
    value = (language or "").strip().lower()
    aliases = {"chinese": "zh", "english": "en", "japanese": "ja", "korean": "ko"}
    return aliases.get(value, value) if value != "auto" else ""


class SherpaOnnxTranscriber(AudioTranscriber):
    """Runs one of the supported CPU model families without importing torch."""

    suppress_consecutive_duplicates = True
    _context_gap = None

    def __init__(self, model: str, language: str | None = None, model_root: Path | None = None,
                 num_threads: int | None = None, sherpa_module: Any | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.model_id = model
        self.output_language = language
        self.language = _language_hint(language)
        self.spec = get_sherpa_model_spec(model)
        self.model_dir = resolve_sherpa_model_dir(model, model_root)
        self.num_threads = num_threads or _thread_count()
        mode = os.environ.get("STREAM_TRANSLATOR_HAAS_P4T", "").strip().lower()
        self._context_gap = None if mode == "off" else 1.0 if mode == "full" else 0.1
        self._reset_model_context()
        if sherpa_module is None:
            try:
                import sherpa_onnx as sherpa_module
            except ImportError as exc:
                raise RuntimeError(
                    "The CPU runtime requires sherpa-onnx. Install the CPU package or run "
                    "pip install sherpa-onnx==2.0.4."
                ) from exc
        print(f"{INFO}Loading CPU sherpa-onnx model: {model} ({self.num_threads} threads)")
        self.recognizer = self._create_recognizer(sherpa_module)

    def _path(self, name: str) -> str:
        return str((self.model_dir / name).resolve())

    def _create_recognizer(self, sherpa: Any):
        common = {"num_threads": self.num_threads, "provider": "cpu", "debug": False}
        if self.spec.family == "transducer":
            return sherpa.OfflineRecognizer.from_transducer(
                encoder=self._path("encoder.int8.onnx"), decoder=self._path("decoder.int8.onnx"),
                joiner=self._path("joiner.int8.onnx"), tokens=self._path("tokens.txt"),
                model_type="nemo_transducer", **common)
        if self.spec.family == "haas_transducer":
            return sherpa.OfflineRecognizer.from_transducer(
                encoder=self._path("encoder.int8.onnx"), decoder=self._path("decoder.onnx"),
                joiner=self._path("joiner.onnx"), tokens=self._path("tokens.txt"),
                model_type="nemo_transducer", feature_dim=128, decoding_method="greedy_search", **common)
        if self.spec.family == "cohere_transcribe":
            language = self.language.replace("_", "-").split("-", 1)[0]
            if language not in {"ar", "de", "el", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt", "vi", "zh"}:
                logging.getLogger(__name__).warning("Unsupported Cohere language %r, using ja", self.language)
                language = "ja"
            factory = getattr(sherpa.OfflineRecognizer, "from_cohere_transcribe", None)
            if factory is None:
                raise RuntimeError("Cohere 需要 sherpa-onnx >= 2.0，請到「ASR 模型管理」重新安裝 CPU ASR Runtime。")
            return factory(
                encoder=self._path("encoder.onnx"), decoder=self._path("decoder.onnx"),
                tokens=self._path("tokens.txt"), language=language, **common)
        if self.spec.family == "sense_voice":
            return sherpa.OfflineRecognizer.from_sense_voice(
                model=self._path("model.int8.onnx"), tokens=self._path("tokens.txt"),
                language=self.language, use_itn=True, **common)
        if self.spec.family == "qwen3_asr":
            return sherpa.OfflineRecognizer.from_qwen3_asr(
                conv_frontend=self._path("conv_frontend.onnx"), encoder=self._path("encoder.int8.onnx"),
                decoder=self._path("decoder.int8.onnx"), tokenizer=self._path("tokenizer"), **common)
        raise AssertionError(f"Unhandled sherpa-onnx model family: {self.spec.family}")

    def _reset_model_context(self):
        self._previous_end = None
        self._previous_audio = None

    def _transcribe_task(self, task: TranslationTask, initial_prompt):
        if (self._context_gap is None or self.spec.family != "haas_transducer"
                or self.disable_transcription_context):
            self._reset_model_context()
            return super()._transcribe_task(task, initial_prompt)

        previous, end = self._previous_audio, self._previous_end
        self._reset_model_context()
        if not task.time_range or not all(math.isfinite(t) for t in task.time_range):
            return self.transcribe(task.audio)
        a, b = task.time_range
        samples = np.asarray(task.audio, dtype=np.float32).reshape(-1)
        if b <= a or not samples.size:
            return self.transcribe(samples)

        # A hard cut or legacy slice already prepends audio. Avoid feeding those samples twice.
        context = None
        if (not task.reset_context and previous is not None
                and 0 <= a - end <= self._context_gap + 1e-9
                and not getattr(task, "audio_overlap_ms", 0)
                and samples.size <= round((b - a) * SAMPLE_RATE) + 160):
            context = previous

        if context is None:
            result = self.transcribe(samples)
        else:
            result = self._decode_with_context(samples, context)

        # Only retain this segment, never its prepended overlap or older context.
        keep = min(round((b - a) * SAMPLE_RATE), 4 * SAMPLE_RATE, samples.size)
        if keep > 0.3 * SAMPLE_RATE:
            self._previous_audio = samples[-keep:].copy()
            self._previous_end = b
        return result

    def _decode_with_context(self, samples, context):
        self._decode_ms = 0.0
        result = self._decode_stream(np.concatenate((context, samples)))
        cut = len(context) / SAMPLE_RATE
        try:
            tokens = list(result.tokens)
            times = list(result.timestamps)
            max_time = cut + len(samples) / SAMPLE_RATE + 0.1
            if (not times or len(tokens) != len(times)
                    or any(not math.isfinite(t) or t < 0 or t > max_time for t in times)
                    or any(left > right for left, right in zip(times, times[1:]))):
                raise ValueError("Missing or invalid token timing")
            current = [token for token, t in zip(tokens, times) if t >= cut]
            if not current:
                raise ValueError("No tokens after context cut")
            buf = bytearray()
            for token in current:
                byte = re.fullmatch(r"<0x([0-9A-Fa-f]{2})>", token)
                buf.extend(bytes([int(byte[1], 16)]) if byte else token.encode("utf-8"))
            text = buf.decode("utf-8").lstrip("、。，．,.!?！？・」』）) 　").strip()
            return text, current or None
        except (AttributeError, TypeError, ValueError, UnicodeError):
            # Never display the combined transcript when the boundary is ambiguous.
            combined_ms = self._decode_ms
            result = self.transcribe(samples)
            self._decode_ms += combined_ms
            return result

    def _decode_stream(self, samples):
        stream = self.recognizer.create_stream()
        stream.accept_waveform(SAMPLE_RATE, samples)
        started = time.perf_counter()
        self.recognizer.decode_stream(stream)
        self._decode_ms = (time.perf_counter() - started) * 1000
        return stream.result

    def transcribe_partial(self, audio: np.ndarray) -> str:
        """Stateless single-shot decode for display-only early previews.

        Never touches P4T audio context (_previous_audio/_previous_end),
        _decode_ms, or _drop_reason.
        """
        samples = np.asarray(audio, dtype=np.float32).reshape(-1)
        if samples.size == 0:
            return ""
        stream = self.recognizer.create_stream()
        stream.accept_waveform(SAMPLE_RATE, samples)
        self.recognizer.decode_stream(stream)
        text = str(getattr(stream.result, "text", "") or "").strip()
        if self.spec.family == "qwen3_asr":
            text = strip_qwen3_asr_markers(text)
            if self.language.split("-")[0].split("_")[0] == "ja" and is_foreign_for_japanese(text):
                return ""
        return text

    def transcribe(self, audio: np.ndarray, initial_prompt: str = None) -> tuple[str, list | None]:
        del initial_prompt  # Offline sherpa models do not share a cross-segment prompt API.
        self._decode_ms = 0.0
        samples = np.asarray(audio, dtype=np.float32).reshape(-1)
        if samples.size == 0:
            self._drop_reason = "empty_audio"
            return "", None
        result = self._decode_stream(samples)
        text = str(getattr(result, "text", "") or "").strip()
        if self.spec.family == "qwen3_asr":
            text = strip_qwen3_asr_markers(text)
        # Only Qwen3-ASR was measured inventing English/Chinese lyrics over singing;
        # other families keep standalone English such as "Thank you!".
        if (
            self.spec.family == "qwen3_asr"
            and self.language.split("-")[0].split("_")[0] == "ja"
            and is_foreign_for_japanese(text)
        ):
            logging.getLogger(__name__).debug("Dropped foreign output for Japanese: %s", text[:80])
            self._drop_reason = "foreign_lyrics"
            return "", None
        try:
            tokens = list(getattr(result, "tokens", []) or [])
        except UnicodeDecodeError:
            # Byte-level BPE tokens (e.g. Cohere) can be a partial UTF-8 character,
            # which the sherpa binding cannot turn into str. The text is still whole.
            tokens = []
        return text, tokens or None
