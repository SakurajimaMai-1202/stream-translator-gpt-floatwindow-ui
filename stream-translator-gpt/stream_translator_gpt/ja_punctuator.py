from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import threading
import time


ALLOWED_PUNCT_LABELS = frozenset({"、", "。", "？", "！"})
JA_PUNCT_ENV_VAR = "STREAM_TRANSLATOR_JA_PUNCT_DIR"
REQUIRED_FILES = ("quantized_ort/punct_4class.int8.onnx", "hf/tokenizer.json", "hf/config.json")
_DEFAULT_LABELS = {0: "O", 1: "、", 2: "。", 3: "？", 4: "！"}


def needs_japanese_punctuation(text: str) -> bool:
    if not text or not re.search(r"[\u3040-\u30ff]", text):
        return False
    length = len(re.sub(r"\s+", "", text))
    if length < 12:
        return False
    count = len(re.findall(r"[、。！？!?，,]", text))
    # This also covers sentence-final punctuation: a marked sentence only
    # qualifies if its existing marks are sparse.
    if count <= 1 and not re.search(r"[。！？!?]", text):
        return True
    return length >= 28 and length / (count + 1) >= 24


def resolve_ja_punct_model_dir(explicit_dir: str | None = None) -> Path | None:
    value = explicit_dir or os.environ.get(JA_PUNCT_ENV_VAR)
    if value:
        directory = Path(value)
        if all((directory / name).is_file() for name in REQUIRED_FILES):
            return directory
    return None


def default_ja_punct_threads(cpu_count: int | None = None) -> int:
    count = cpu_count if cpu_count is not None else (os.cpu_count() or 2)
    return 1 if count <= 4 else 2


def should_preload_ja_punct(cpu_count: int | None = None) -> bool:
    count = cpu_count if cpu_count is not None else (os.cpu_count() or 2)
    return count >= 6


class JapanesePunctuator:
    def __init__(self, model_dir: str | Path | None = None, *, comma_threshold: float = 0.8,
                 question_threshold: float = 0.8, exclaim_threshold: float = 1.01,
                 intra_op_num_threads: int | None = None):
        self.model_dir = model_dir or os.environ.get(JA_PUNCT_ENV_VAR)
        self.comma_threshold = comma_threshold
        self.question_threshold = question_threshold
        self.exclaim_threshold = exclaim_threshold
        self.intra_op_num_threads = (
            max(1, int(intra_op_num_threads)) if intra_op_num_threads is not None
            else default_ja_punct_threads()
        )
        self._lock = threading.Lock()
        self._preload_started = False
        self._session = None
        self._disabled = False
        self._warned_inference = False
        self._max_position_embeddings = 512

    def _disable(self, error: Exception) -> None:
        if not self._disabled:
            print(f"[WARNING] [JapanesePunctuator] disabled: {error}", file=sys.stderr, flush=True)
        self._disabled = True

    def load(self) -> bool:
        if self._session is not None:
            return True
        if self._disabled:
            return False
        with self._lock:
            if self._session is not None:
                return True
            if self._disabled:
                return False

            started_at = time.perf_counter()
            try:
                directory = resolve_ja_punct_model_dir(str(self.model_dir) if self.model_dir else None)
                if directory is None:
                    raise FileNotFoundError("Japanese punctuation model files are missing")
                import onnxruntime as ort
                from tokenizers import Tokenizer

                config = json.loads((directory / REQUIRED_FILES[2]).read_text(encoding="utf-8"))
                self._labels = {int(k): v for k, v in (config.get("id2label") or _DEFAULT_LABELS).items()}
                self._max_position_embeddings = int(config.get("max_position_embeddings", 512))
                self._tokenizer = Tokenizer.from_file(str(directory / REQUIRED_FILES[1]))
                options = ort.SessionOptions()
                options.intra_op_num_threads = self.intra_op_num_threads
                options.inter_op_num_threads = 1
                if hasattr(options, "add_session_config_entry"):
                    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
                self._session = ort.InferenceSession(
                    str(directory / REQUIRED_FILES[0]), sess_options=options, providers=["CPUExecutionProvider"],
                )
            except Exception as error:
                self._disable(error)
                return False

            elapsed_ms = (time.perf_counter() - started_at) * 1000
            print(f"[INFO] [Punctuator] loaded hayamimi-punct-ja-4class (threads={self.intra_op_num_threads}) "
                  f"in {elapsed_ms:.1f}ms", file=sys.stderr, flush=True)
            return True

    def start_preload(self) -> bool:
        with self._lock:
            if self._session is not None or self._disabled or self._preload_started:
                return False
            self._preload_started = True
            threading.Thread(name="ja-punct-preload", target=self.load, daemon=True).start()
            return True

    def restore(self, text: str) -> str:
        if not needs_japanese_punctuation(text):
            return text
        if not self.load():
            return text
        try:
            import numpy as np

            clean_text = re.sub(r"[、。？！?!，,]", "", text)
            encoding = self._tokenizer.encode(clean_text)
            if len(encoding.ids) > self._max_position_embeddings:
                return text
            values = {"input_ids": encoding.ids, "attention_mask": encoding.attention_mask,
                      "token_type_ids": encoding.type_ids}
            inputs = {item.name: np.asarray([values[item.name]], dtype=np.int64)
                      for item in self._session.get_inputs()}
            logits = self._session.run(None, inputs)[0][0]
            thresholds = {"、": self.comma_threshold, "？": self.question_threshold,
                          "！": self.exclaim_threshold}
            parts = []
            prev_end = 0
            for (start, end), scores in zip(encoding.offsets, logits, strict=True):
                if start == end or start < prev_end:
                    continue
                index = int(np.argmax(scores))
                probability = 1.0 / np.exp(scores - scores[index]).sum()
                label = self._labels.get(index)
                parts.append(clean_text[prev_end:end])
                if label in ALLOWED_PUNCT_LABELS and probability >= thresholds.get(label, 0.0):
                    parts.append(label)
                prev_end = end
            parts.append(clean_text[prev_end:])
            return "".join(parts)
        except Exception as error:
            if not self._warned_inference:
                print(f"[WARNING] [JapanesePunctuator] inference failed: {error}", file=sys.stderr, flush=True)
                self._warned_inference = True
            return text
