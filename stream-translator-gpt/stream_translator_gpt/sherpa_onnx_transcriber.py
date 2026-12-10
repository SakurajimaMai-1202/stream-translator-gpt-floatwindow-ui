"""Unified CPU ASR adapter backed by sherpa-onnx INT8 models."""

from __future__ import annotations

import logging
import os
import re
import unicodedata
from pathlib import Path
from typing import Any

import numpy as np

from .audio_transcriber import AudioTranscriber
from .common import INFO, SAMPLE_RATE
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


def _thread_count() -> int:
    configured = os.environ.get("SHERPA_ONNX_NUM_THREADS", "").strip()
    if configured:
        return max(1, int(configured))
    return max(1, min(4, (os.cpu_count() or 2) // 2))


def _language_hint(language: str | None) -> str:
    value = (language or "").strip().lower()
    aliases = {"chinese": "zh", "english": "en", "japanese": "ja", "korean": "ko"}
    return aliases.get(value, value) if value != "auto" else ""


class SherpaOnnxTranscriber(AudioTranscriber):
    """Runs one of the supported CPU model families without importing torch."""

    suppress_consecutive_duplicates = True

    def __init__(self, model: str, language: str | None = None, model_root: Path | None = None,
                 num_threads: int | None = None, sherpa_module: Any | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.model_id = model
        self.output_language = language
        self.language = _language_hint(language)
        self.spec = get_sherpa_model_spec(model)
        self.model_dir = resolve_sherpa_model_dir(model, model_root)
        self.num_threads = num_threads or _thread_count()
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
            encoder = "encoder.int8.onnx"
            if not (self.model_dir / encoder).is_file():
                encoder = "encoder.quantized.onnx"
            return sherpa.OfflineRecognizer.from_transducer(
                encoder=self._path(encoder), decoder=self._path("decoder.onnx"),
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
        if self.spec.family == "nemo_ctc":
            return sherpa.OfflineRecognizer.from_nemo_ctc(
                model=self._path("model.int8.onnx"), tokens=self._path("tokens.txt"), **common)
        if self.spec.family == "sense_voice":
            return sherpa.OfflineRecognizer.from_sense_voice(
                model=self._path("model.int8.onnx"), tokens=self._path("tokens.txt"),
                language=self.language, use_itn=True, **common)
        if self.spec.family == "funasr_nano":
            return sherpa.OfflineRecognizer.from_funasr_nano(
                encoder_adaptor=self._path("encoder_adaptor.int8.onnx"), llm=self._path("llm.int8.onnx"),
                embedding=self._path("embedding.int8.onnx"), tokenizer=self._path("Qwen3-0.6B"),
                language=self.language, itn=True, **common)
        if self.spec.family == "qwen3_asr":
            return sherpa.OfflineRecognizer.from_qwen3_asr(
                conv_frontend=self._path("conv_frontend.onnx"), encoder=self._path("encoder.int8.onnx"),
                decoder=self._path("decoder.int8.onnx"), tokenizer=self._path("tokenizer"), **common)
        raise AssertionError(f"Unhandled sherpa-onnx model family: {self.spec.family}")

    def transcribe(self, audio: np.ndarray, initial_prompt: str = None) -> tuple[str, list | None]:
        del initial_prompt  # Offline sherpa models do not share a cross-segment prompt API.
        samples = np.asarray(audio, dtype=np.float32).reshape(-1)
        if samples.size == 0:
            return "", None
        stream = self.recognizer.create_stream()
        stream.accept_waveform(SAMPLE_RATE, samples)
        self.recognizer.decode_stream(stream)
        result = stream.result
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
            return "", None
        try:
            tokens = list(getattr(result, "tokens", []) or [])
        except UnicodeDecodeError:
            # Byte-level BPE tokens (e.g. Cohere) can be a partial UTF-8 character,
            # which the sherpa binding cannot turn into str. The text is still whole.
            tokens = []
        return text, tokens or None
