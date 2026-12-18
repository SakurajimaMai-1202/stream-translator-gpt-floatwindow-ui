import json
from difflib import SequenceMatcher
import logging
import os
import re
import sys
import queue
import time
from collections import Counter
import threading
import unicodedata
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any


ASR_CORRECTION_LOG_MAX_BYTES = 5 * 1024 * 1024
ASR_CORRECTION_LOG_BACKUP_COUNT = 5
_ASR_CORRECTION_LOGGER_NAME = "asr.corrections"
_ASR_CORRECTION_CANDIDATE_LOGGER_NAME = "asr.correction_candidates"
_asr_correction_log_handler: RotatingFileHandler | None = None
_asr_correction_log_path: Path | None = None
_asr_correction_candidate_log_handler: RotatingFileHandler | None = None
_asr_correction_candidate_log_path: Path | None = None
_asr_correction_candidate_summary_path: Path | None = None
_asr_correction_candidate_records: dict[str, dict[str, Any]] = {}
_asr_correction_log_lock = threading.RLock()
_learning_generation = 0
ASR_CORRECTION_CANDIDATE_LOG_MAX_BYTES = 5 * 1024 * 1024
ASR_CORRECTION_CANDIDATE_LOG_BACKUP_COUNT = 5
ASR_CORRECTION_CANDIDATE_MAX_RECORDS = 500
ASR_CORRECTION_CANDIDATE_MIN_OBSERVATIONS = 2


class DropStats:
    def __init__(self):
        self.counts = Counter()
        self._window = Counter()
        self._timer = None
        self._last_debug = {}
        self._lock = threading.Lock()

    def record(self, reason):
        debug_count = None
        with self._lock:
            self.counts[reason] += 1
            if not self._window:
                timer = threading.Timer(60, self._report)
                timer.daemon = True
                self._timer = timer
                timer.start()
            self._window[reason] += 1
            now = time.monotonic()
            if now - self._last_debug.get(reason, -float("inf")) >= 1:
                self._last_debug[reason] = now
                debug_count = self.counts[reason]
        if debug_count is not None:
            print(f"[DEBUG] ASR drop reason={reason} count={debug_count}", file=sys.stderr, flush=True)

    def _report(self):
        self.flush(timer=threading.current_thread())

    def flush(self, timer=None):
        with self._lock:
            if timer is not None and timer is not self._timer:
                return
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            counts, self._window = self._window, Counter()
        if counts:
            summary = " ".join(f"{key}={value}" for key, value in sorted(counts.items()))
            print(f"[INFO] ASR drops last 60s: {summary}", file=sys.stderr, flush=True)


asr_drops = DropStats()


def resolve_asr_correction_log_path() -> Path:
    """Resolve the standalone ASR correction JSONL log path."""
    configured_path = os.environ.get("STREAM_TRANSLATOR_ASR_CORRECTION_LOG", "").strip()
    if configured_path:
        return Path(configured_path).expanduser()

    configured_dir = os.environ.get("STREAM_TRANSLATOR_ASR_CORRECTION_LOG_DIR", "").strip()
    if configured_dir:
        return Path(configured_dir).expanduser() / "asr_corrections.log"

    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "logs" / "asr_corrections.log"

    # Development checkout: keep this beside the backend.log family.
    project_root = Path(__file__).resolve().parents[2]
    return project_root / "app" / "logs" / "asr_corrections.log"


def _resolve_asr_auxiliary_log_path(filename: str) -> Path:
    configured_dir = os.environ.get("STREAM_TRANSLATOR_ASR_CORRECTION_LOG_DIR", "").strip()
    if configured_dir:
        return Path(configured_dir).expanduser() / filename

    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "logs" / filename

    project_root = Path(__file__).resolve().parents[2]
    return project_root / "app" / "logs" / filename


def configure_asr_correction_logging(enabled: bool, log_path: str | Path | None = None) -> None:
    """Enable or disable the standalone ASR correction JSONL log."""
    global _asr_correction_log_handler, _asr_correction_log_path

    logger = logging.getLogger(_ASR_CORRECTION_LOGGER_NAME)
    logger.propagate = False
    logger.setLevel(logging.INFO)

    with _asr_correction_log_lock:
        if not enabled:
            if _asr_correction_log_handler is not None:
                logger.removeHandler(_asr_correction_log_handler)
                _asr_correction_log_handler.close()
                _asr_correction_log_handler = None
                _asr_correction_log_path = None
            return

        resolved_path = Path(log_path).expanduser() if log_path else resolve_asr_correction_log_path()
        resolved_path.parent.mkdir(parents=True, exist_ok=True)

        if (
            _asr_correction_log_handler is not None
            and _asr_correction_log_path == resolved_path
        ):
            return

        if _asr_correction_log_handler is not None:
            logger.removeHandler(_asr_correction_log_handler)
            _asr_correction_log_handler.close()

        handler = RotatingFileHandler(
            resolved_path,
            maxBytes=ASR_CORRECTION_LOG_MAX_BYTES,
            backupCount=ASR_CORRECTION_LOG_BACKUP_COUNT,
            encoding="utf-8",
            delay=True,
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        _asr_correction_log_handler = handler
        _asr_correction_log_path = resolved_path


def log_asr_correction(payload: dict[str, Any]) -> None:
    """Write one JSON object to the standalone ASR correction log."""
    logger = logging.getLogger(_ASR_CORRECTION_LOGGER_NAME)
    if _asr_correction_log_handler is None:
        return
    logger.info(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def _normalize_candidate_text(value: str, case_sensitive: bool = False) -> str:
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    normalized = "".join(
        chr(ord(character) - 0x60)
        if "\u30a1" <= character <= "\u30f6"
        else character
        for character in normalized
    )
    normalized = re.sub(r"\s+", "", normalized)
    return normalized if case_sensitive else normalized.casefold()


def _candidate_chunks(value: str, case_sensitive: bool = False) -> list[str]:
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    return [
        chunk.strip() for chunk in re.split(
            r"[\s\u3000,\uFF0C.\u3002!?\uFF01\uFF1F\u3001;\uFF1B:\uFF1A\u300C\u300D\u300E\u300F\uFF08\uFF09()\u3010\u3011\[\]\u3008\u3009<>\u2026\u2014\u2013\-_/\\|]+",
            normalized,
        ) if chunk.strip()
    ]


def _contains_meaningful_text(value: str) -> bool:
    return any(character.isalnum() for character in value)


def _name_core(value: str) -> str:
    for suffix in ("ちゃん", "さん", "くん", "さま", "様", "氏"):
        if value.endswith(suffix) and len(value) - len(suffix) >= 3:
            return value[:-len(suffix)]
    return value


def _candidate_score(normalized_anchor: str, normalized_candidate: str) -> float:
    target_length = len(normalized_anchor)
    anchor_core = _name_core(normalized_anchor)
    raw_score = SequenceMatcher(
        None,
        normalized_anchor,
        normalized_candidate,
    ).ratio()
    score = raw_score - (
        0.06 * abs(target_length - len(normalized_candidate))
    )
    if target_length == len(normalized_candidate):
        differing_indexes = [
            index
            for index, (left, right) in enumerate(zip(
                normalized_anchor,
                normalized_candidate,
            ))
            if left != right
        ]
        trailing_particle = (
            differing_indexes == [target_length - 1]
            and normalized_candidate[-1] in "がはをにでとのもへ"
        )
        if len(differing_indexes) == 1 and not trailing_particle:
            score = max(score, 0.97)
    if (
        len(anchor_core) >= 3
        and normalized_candidate == anchor_core
    ):
        score = max(score, 0.90)
    if (
        len(normalized_candidate) >= 4
        and abs(target_length - len(normalized_candidate)) <= 3
        and (
            normalized_anchor.startswith(normalized_candidate)
            or normalized_candidate.startswith(normalized_anchor)
        )
    ):
        length_difference = abs(
            target_length - len(normalized_candidate)
        )
        prefix_score = 0.92 - 0.02 * length_difference
        if (
            normalized_anchor.startswith(normalized_candidate)
            and normalized_candidate != anchor_core
        ):
            prefix_score = 0.96 - 0.01 * length_difference
        score = max(score, prefix_score)
    return score


def configure_asr_correction_learning(
    enabled: bool,
    candidate_log_path: str | Path | None = None,
    summary_path: str | Path | None = None,
) -> None:
    """Enable or disable unmatched ASR candidate collection."""
    global _asr_correction_candidate_log_handler
    global _asr_correction_candidate_log_path, _asr_correction_candidate_summary_path
    global _asr_correction_candidate_records, _learning_generation

    logger = logging.getLogger(_ASR_CORRECTION_CANDIDATE_LOGGER_NAME)
    logger.propagate = False
    logger.setLevel(logging.INFO)

    with _asr_correction_log_lock:
        _learning_generation += 1
        if not enabled:
            if _asr_correction_candidate_log_handler is not None:
                logger.removeHandler(_asr_correction_candidate_log_handler)
                _asr_correction_candidate_log_handler.close()
            _asr_correction_candidate_log_handler = None
            _asr_correction_candidate_log_path = None
            _asr_correction_candidate_summary_path = None
            _asr_correction_candidate_records = {}
            return

        resolved_log_path = (
            Path(candidate_log_path).expanduser()
            if candidate_log_path
            else _resolve_asr_auxiliary_log_path("asr_correction_candidates.log")
        )
        resolved_summary_path = (
            Path(summary_path).expanduser()
            if summary_path
            else _resolve_asr_auxiliary_log_path("asr_correction_suggestions.json")
        )
        resolved_log_path.parent.mkdir(parents=True, exist_ok=True)
        resolved_summary_path.parent.mkdir(parents=True, exist_ok=True)

        if (
            _asr_correction_candidate_log_handler is not None
            and _asr_correction_candidate_log_path == resolved_log_path
            and _asr_correction_candidate_summary_path == resolved_summary_path
        ):
            return

        if _asr_correction_candidate_log_handler is not None:
            logger.removeHandler(_asr_correction_candidate_log_handler)
            _asr_correction_candidate_log_handler.close()

        handler = RotatingFileHandler(
            resolved_log_path,
            maxBytes=ASR_CORRECTION_CANDIDATE_LOG_MAX_BYTES,
            backupCount=ASR_CORRECTION_CANDIDATE_LOG_BACKUP_COUNT,
            encoding="utf-8",
            delay=True,
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        _asr_correction_candidate_log_handler = handler
        _asr_correction_candidate_log_path = resolved_log_path
        _asr_correction_candidate_summary_path = resolved_summary_path

        _asr_correction_candidate_records = {}
        if resolved_summary_path.exists():
            try:
                payload = json.loads(resolved_summary_path.read_text(encoding="utf-8"))
                version = payload.get("version") if isinstance(payload, dict) else None
                records = []
                if version == 2:
                    records.extend(payload.get("records", []))
                    records.extend(payload.get("pending_records", []))
                if isinstance(records, list):
                    for record in records:
                        if not isinstance(record, dict):
                            continue
                        normalized_alias = str(record.get("normalized_alias") or "").strip()
                        canonical = str(record.get("canonical") or "").strip()
                        if normalized_alias and canonical:
                            key = f"{normalized_alias}\0{canonical}"
                            record.setdefault("last_seen", datetime.now(timezone.utc).isoformat())
                            _asr_correction_candidate_records[key] = record
            except (OSError, TypeError, ValueError, json.JSONDecodeError):
                _asr_correction_candidate_records = {}


def _apply_suggestions_clear():
    """Read the external clear watermark before merging observations or writing."""
    try:
        payload = json.loads(_asr_correction_candidate_summary_path.read_text(encoding="utf-8"))
        cleared_at = payload.get("cleared_at")
        cutoff = datetime.fromisoformat(cleared_at)
        if cutoff.tzinfo is None:
            return None
        for key, record in list(_asr_correction_candidate_records.items()):
            seen = datetime.fromisoformat(record["last_seen"])
            if seen < cutoff:
                del _asr_correction_candidate_records[key]
        return cleared_at
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _write_candidate_summary() -> None:
    if _asr_correction_candidate_summary_path is None:
        return
    from filelock import FileLock

    # Serialize the watermark check and replacement with the admin clear.
    with FileLock(str(_asr_correction_candidate_summary_path) + ".lock", timeout=1):
        _replace_candidate_summary()


def _replace_candidate_summary():
    cleared_at = _apply_suggestions_clear()
    for record in _asr_correction_candidate_records.values():
        record.setdefault("reading_match", None)
    all_records = sorted(
        _asr_correction_candidate_records.values(),
        key=lambda record: (
            -int(record.get("count", 0)),
            -float(record.get("best_score", 0)),
            str(record.get("alias", "")),
        ),
    )
    records = [
        record for record in all_records
        if int(record.get("count", 0)) >= ASR_CORRECTION_CANDIDATE_MIN_OBSERVATIONS
    ][:ASR_CORRECTION_CANDIDATE_MAX_RECORDS]
    pending_records = [
        record for record in all_records
        if int(record.get("count", 0)) < ASR_CORRECTION_CANDIDATE_MIN_OBSERVATIONS
    ][:ASR_CORRECTION_CANDIDATE_MAX_RECORDS]
    payload = {
        "version": 2,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "minimum_observations": ASR_CORRECTION_CANDIDATE_MIN_OBSERVATIONS,
        "records": records,
        "pending_records": pending_records,
    }
    if cleared_at:
        payload["cleared_at"] = cleared_at
    temporary_path = _asr_correction_candidate_summary_path.with_name(
        f"{_asr_correction_candidate_summary_path.name}.tmp"
    )
    temporary_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(temporary_path, _asr_correction_candidate_summary_path)


def observe_asr_correction_candidate(
    corrector: "ASRTermCorrector",
    text: str,
    *,
    segment_id: int | None = None,
    time_range: tuple[float, float] | None = None,
    asr_engine: str | None = None,
    asr_model: str | None = None,
    language: str | None = None,
    defer_write: bool = False,
    generation: int | None = None,
) -> int | None:
    """Record an unmatched transcript and conservative alias suggestions."""
    if _asr_correction_candidate_log_handler is None or not text or not corrector.has_canonicals:
        return

    try:
        suggestions = corrector.suggest_aliases(text)
        normalized_text = _normalize_candidate_text(
            text,
            case_sensitive=corrector.case_sensitive,
        )
        if not normalized_text or not _contains_meaningful_text(normalized_text):
            return
        with _asr_correction_log_lock:
            if generation is not None and generation != _learning_generation:
                return
            now = datetime.now(timezone.utc).isoformat()
            engine_label = asr_engine or "unknown"
            suggestion_counts: list[dict[str, Any]] = []

            if suggestions:
                _apply_suggestions_clear()
            for suggestion in suggestions:
                alias = str(suggestion.get("alias") or "").strip()
                canonical = str(suggestion.get("canonical") or "").strip()
                normalized_alias = _normalize_candidate_text(
                    alias,
                    case_sensitive=corrector.case_sensitive,
                )
                if not alias or not canonical or not _contains_meaningful_text(normalized_alias):
                    continue

                key = f"{normalized_alias}\0{canonical}"
                record = _asr_correction_candidate_records.get(key)
                if record is None:
                    record = {
                        "alias": alias,
                        "normalized_alias": normalized_alias,
                        "canonical": canonical,
                        "count": 0,
                        "first_seen": now,
                        "last_seen": now,
                        "best_score": 0.0,
                        "examples": [],
                        "asr_engines": [],
                    }
                    _asr_correction_candidate_records[key] = record

                reading_match = suggestion.get("reading_match")
                if record.get("reading_match") is not True:
                    record["reading_match"] = reading_match
                record["count"] = int(record.get("count", 0)) + 1
                record["last_seen"] = now
                score = float(suggestion.get("score", 0))
                record["best_score"] = max(float(record.get("best_score", 0)), score)
                if score >= float(record.get("best_score", 0)):
                    record["alias"] = alias
                    if suggestion.get("matched_anchor"):
                        record["matched_anchor"] = suggestion["matched_anchor"]

                examples = list(record.get("examples") or [])
                if text not in examples:
                    examples.append(text)
                record["examples"] = examples[-5:]

                engines = list(record.get("asr_engines") or [])
                if engine_label not in engines:
                    engines.append(engine_label)
                record["asr_engines"] = engines[:20]
                suggestion_counts.append({
                    "alias": record["alias"],
                    "canonical": canonical,
                    "count": record["count"],
                    "score": score,
                })

            logger = logging.getLogger(_ASR_CORRECTION_CANDIDATE_LOGGER_NAME)
            logger.info(json.dumps({
                "timestamp": now,
                "event": "unmatched_observation",
                "segment_id": segment_id,
                "time_range": list(time_range) if time_range else None,
                "asr_engine": asr_engine,
                "asr_model": asr_model,
                "language": language,
                "text": text,
                "suggestions": suggestions,
                "suggestion_counts": suggestion_counts,
            }, ensure_ascii=False, separators=(",", ":")))
            if suggestion_counts and not defer_write:
                _write_candidate_summary()
            return len(suggestion_counts)
    except Exception as exc:
        print(f"[WARNING] ASR candidate observation failed: {type(exc).__name__}", file=sys.stderr, flush=True)


class CandidateLearningWorker:
    WRITE_INTERVAL = 5.0
    QUEUE_WARNING_INTERVAL = 30.0

    def __init__(self, corrector):
        global _learning_generation
        with _asr_correction_log_lock:
            _learning_generation += 1
            self._generation = _learning_generation
        self._stop_at = float("inf")
        self._corrector = corrector
        self._queue = queue.Queue(maxsize=256)
        self._closing = threading.Event()
        self._submit_lock = threading.Lock()
        self.suggestions_written = 0
        self.dropped = 0
        self.write_failures = 0
        self._last_queue_warning = -float("inf")
        self._thread = threading.Thread(target=self._run, name="asr-candidate-learning", daemon=True)
        self._thread.start()

    def submit(self, text, **metadata):
        dropped = None
        with self._submit_lock:
            if self._closing.is_set():
                return
            try:
                self._queue.put_nowait((text, metadata))
            except queue.Full:
                self.dropped += 1
                now = time.monotonic()
                if now - self._last_queue_warning >= self.QUEUE_WARNING_INTERVAL:
                    self._last_queue_warning = now
                    dropped = self.dropped
        if dropped is not None:
            print(f"[WARNING] ASR learning queue full dropped={dropped}", file=sys.stderr, flush=True)

    def _run(self):
        pending = 0
        shutdown_started = False
        deadline = None
        while True:
            if self._generation != _learning_generation:
                return
            # Reserve the last second for the file lock and final batch.
            stopping = self._closing.is_set() and (
                self._queue.empty() or time.monotonic() >= self._stop_at
            )
            # Save the existing batch before another potentially slow observation.
            if self._closing.is_set() and not shutdown_started:
                shutdown_started = True
                if pending:
                    deadline = 0
            if pending and (stopping or time.monotonic() >= deadline):
                try:
                    with _asr_correction_log_lock:
                        if self._generation != _learning_generation:
                            return
                        _write_candidate_summary()
                except Exception as exc:
                    self.write_failures += 1
                    print(f"[WARNING] ASR suggestion write failed: {type(exc).__name__} "
                          f"count={self.write_failures}", file=sys.stderr, flush=True)
                    deadline = time.monotonic() + self.WRITE_INTERVAL
                else:
                    self.suggestions_written += pending
                    pending = 0
                    deadline = None
            if stopping:
                return
            timeout = 0.25 if deadline is None else min(0.25, max(0, deadline - time.monotonic()))
            try:
                text, metadata = self._queue.get(timeout=timeout)
            except queue.Empty:
                continue
            try:
                count = observe_asr_correction_candidate(self._corrector, text, defer_write=True,
                                                         generation=self._generation, **metadata)
                if count:
                    pending += count
                    if deadline is None:
                        deadline = time.monotonic() + self.WRITE_INTERVAL
            except Exception as exc:
                print(f"[WARNING] ASR learning worker failed: {type(exc).__name__}", file=sys.stderr, flush=True)
            finally:
                self._queue.task_done()

    def flush(self):
        """Wait for queued observations. Only shutdown forces an early disk write."""
        self._queue.join()

    def close(self):
        with self._submit_lock:
            self._stop_at = min(self._stop_at, time.monotonic() + 1.9)
            self._closing.set()
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout=3)
            if self._thread.is_alive():
                print("[WARNING] ASR learning worker shutdown timed out", file=sys.stderr, flush=True)


class ASRTermCorrector:
    """Apply non-chaining ASR term corrections using longest aliases first."""

    def __init__(self, rules: Any = None, case_sensitive: bool = False):
        self._reading_tokenizer = None
        self._reading_attempted = False
        self._anchor_readings = {}
        self.case_sensitive = bool(case_sensitive)
        self._replacements: dict[str, str] = {}
        self._canonicals: list[str] = []
        self._suggestion_targets: list[dict[str, Any]] = []
        aliases: list[str] = []

        for rule in self._normalize_rules(rules):
            canonical = str(rule.get("canonical") or "").strip()
            if not canonical:
                continue
            if canonical not in self._canonicals:
                self._canonicals.append(canonical)
            suggestion_anchors = [canonical]
            for alias in rule.get("aliases") or []:
                alias = str(alias or "").strip()
                if not alias or alias == canonical:
                    continue
                if len(alias) < 2 and re.search(
                    r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U000323af"
                    r"\u3040-\u30ff\u31f0-\u31ff\uff66-\uff9d"
                    r"\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]",
                    alias,
                ):
                    continue
                suggestion_anchors.append(alias)
                key = alias if self.case_sensitive else alias.casefold()
                if key in self._replacements:
                    continue
                self._replacements[key] = canonical
                aliases.append(alias)
            self._suggestion_targets.append({
                "canonical": canonical,
                "anchors": list(dict.fromkeys(suggestion_anchors)),
            })

        aliases.sort(key=len, reverse=True)
        flags = 0 if self.case_sensitive else re.IGNORECASE
        self._pattern = re.compile(
            "|".join(
                (r"(?<![A-Za-z0-9_])" if re.fullmatch(r"[A-Za-z0-9]", alias[0]) else "")
                + re.escape(alias)
                + (r"(?![A-Za-z0-9_])" if re.fullmatch(r"[A-Za-z0-9]", alias[-1]) else "")
                for alias in aliases
            ),
            flags,
        ) if aliases else None

    @property
    def has_canonicals(self) -> bool:
        return bool(self._canonicals)

    def suggest_aliases(self, text: str, minimum_score: float = 0.82) -> list[dict[str, Any]]:
        """Suggest short alias spans by comparing canonical names and known aliases."""
        if not text or not self._suggestion_targets:
            return []

        tokenizer = self._get_reading_tokenizer()
        if tokenizer is not None:
            try:
                return self._suggest_readings(text, tokenizer, minimum_score)
            except Exception:
                logging.getLogger(__name__).debug("Reading tokenizer failed; using surfaces", exc_info=True)
        normalized_text = _normalize_candidate_text(
            text,
            case_sensitive=self.case_sensitive,
        )
        suggestions: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()

        for target in self._suggestion_targets:
            canonical = str(target["canonical"])
            anchors = [
                (anchor, _normalize_candidate_text(
                    anchor,
                    case_sensitive=self.case_sensitive,
                ))
                for anchor in target["anchors"]
            ]
            anchors = [item for item in anchors if len(item[1]) >= 3]
            if not anchors:
                continue
            if any(normalized_anchor in normalized_text for _, normalized_anchor in anchors):
                continue
            known_aliases = {normalized for _, normalized in anchors}

            best_candidate: str | None = None
            best_anchor: str | None = None
            best_score = 0.0
            for chunk in _candidate_chunks(text, case_sensitive=self.case_sensitive):
                for anchor, normalized_anchor in anchors:
                    target_length = len(normalized_anchor)
                    anchor_core = _name_core(normalized_anchor)
                    lengths = set(range(
                        max(3, target_length - 3),
                        min(len(chunk), target_length + 2) + 1,
                    ))
                    if len(anchor_core) >= 3:
                        lengths.update(range(
                            max(3, len(anchor_core) - 1),
                            min(len(chunk), len(anchor_core) + 1) + 1,
                        ))

                    for length in sorted(lengths):
                        for start in range(0, len(chunk) - length + 1):
                            candidate = chunk[start:start + length]
                            normalized_candidate = _normalize_candidate_text(
                                candidate,
                                case_sensitive=self.case_sensitive,
                            )
                            if normalized_candidate in known_aliases:
                                continue

                            score = _candidate_score(normalized_anchor, normalized_candidate)

                            if score > best_score:
                                best_candidate = candidate
                                best_anchor = anchor
                                best_score = score

            if best_candidate is None or best_score < minimum_score:
                continue
            normalized_candidate = _normalize_candidate_text(
                best_candidate,
                case_sensitive=self.case_sensitive,
            )
            key = (normalized_candidate, canonical)
            if key in seen:
                continue
            seen.add(key)
            suggestion = {
                "alias": best_candidate,
                "canonical": canonical,
                "score": round(best_score, 3),
                "reading_match": None,
            }
            if best_anchor:
                suggestion["matched_anchor"] = best_anchor
            suggestions.append(suggestion)

        return sorted(suggestions, key=lambda item: -float(item["score"]))[:5]

    def _get_reading_tokenizer(self):
        # No import or path mutation on the normal correction path.
        if self._reading_tokenizer is not None:
            return self._reading_tokenizer
        if self._reading_attempted or _asr_correction_candidate_log_handler is None:
            return None
        self._reading_attempted = True
        addon = os.environ.get("STREAM_TRANSLATOR_READING_ADDON", "").strip()
        if not addon:
            return None
        # The first load compiles Janome's dictionary (~2.5 s measured), which
        # would stall subtitles on the ASR thread; load it in the background
        # and keep using surface matching until it is ready.
        threading.Thread(target=self._load_reading_tokenizer, args=(Path(addon).resolve(),),
                         daemon=True, name="reading-tokenizer").start()
        return None

    def _load_reading_tokenizer(self, root: Path) -> None:
        try:
            sys.path.insert(0, str(root))
            import janome
            if not Path(janome.__file__).resolve().is_relative_to(root):
                raise ImportError("Janome did not load from the reading add-on")
            from janome.tokenizer import Tokenizer
            self._reading_tokenizer = Tokenizer()
        except Exception:
            logging.getLogger(__name__).debug("Reading add-on unavailable", exc_info=True)
        finally:
            if str(root) in sys.path:
                sys.path.remove(str(root))

    def _suggest_readings(self, text, tokenizer, minimum_score):
        def normalize(value):
            return _normalize_candidate_text(value, self.case_sensitive)

        def tokens(value):
            return [(token.surface, normalize(
                token.surface if token.reading == "*" else token.reading
            )) for token in tokenizer.tokenize(value)]

        chunks = [tokens(chunk) for chunk in _candidate_chunks(text)]
        normalized_text = normalize(text)
        suggestions = []
        for target in self._suggestion_targets:
            anchors = target["anchors"]
            known = {normalize(anchor) for anchor in anchors}
            if any(len(anchor) >= 3 and anchor in normalized_text for anchor in known):
                continue
            best = None
            for anchor in anchors:
                if anchor not in self._anchor_readings:
                    self._anchor_readings[anchor] = "".join(reading for _, reading in tokens(anchor))
                reading = self._anchor_readings[anchor]
                if len(reading) < 3:
                    continue
                for chunk in chunks:
                    for start in range(len(chunk)):
                        surface = candidate_reading = ""
                        for end in range(start, len(chunk)):
                            surface += chunk[end][0]
                            candidate_reading += chunk[end][1]
                            if len(candidate_reading) > len(reading) + 3:
                                break
                            if len(candidate_reading) < 3 or normalize(surface) in known:
                                continue
                            score = _candidate_score(reading, candidate_reading)
                            if score >= minimum_score and (best is None or score > best["score"]):
                                best = {"alias": surface, "canonical": target["canonical"],
                                        "matched_anchor": anchor, "score": score,
                                        "reading_match": candidate_reading == reading}
            if best is not None:
                best["score"] = round(best["score"], 3)
                suggestions.append(best)
        return sorted(suggestions, key=lambda item: -item["score"])[:5]

    @staticmethod
    def _normalize_rules(rules: Any) -> list[dict[str, Any]]:
        if rules is None or rules == "":
            return []
        if isinstance(rules, str):
            try:
                rules = json.loads(rules)
            except ValueError as exc:
                print(f"[WARNING] ASR rules rejected=1 (JSON document, rule count unknown): {exc}",
                      file=sys.stderr, flush=True)
                return []
        if not isinstance(rules, list):
            print("[WARNING] ASR rules rejected=1: expected a list", file=sys.stderr, flush=True)
            return []
        valid = []
        errors = Counter()
        for rule in rules:
            if not isinstance(rule, dict):
                errors["expected object"] += 1
                continue
            name = rule.get("canonical")
            if isinstance(name, (int, float)):
                name = str(name)
            if not isinstance(name, str) or not name.strip():
                errors["invalid canonical"] += 1
                continue
            aliases = rule.get("aliases")
            if isinstance(aliases, str):
                aliases = aliases.split(",")
            if aliases is None:
                aliases = []
            if not isinstance(aliases, list):
                errors["invalid aliases"] += 1
                continue
            valid.append({**rule, "canonical": name,
                          "aliases": [str(a) for a in aliases if isinstance(a, (str, int, float))]})
        if errors:
            print(f"[WARNING] ASR rules rejected={sum(errors.values())}: {dict(errors)}",
                  file=sys.stderr, flush=True)
        return valid

    def apply(self, text: str) -> str:
        corrected, _ = self.apply_with_details(text)
        return corrected

    def apply_with_details(self, text: str) -> tuple[str, list[dict[str, str]]]:
        """Apply corrections and return the matched alias details."""
        if not text or self._pattern is None:
            return text, []

        matches: list[dict[str, str]] = []

        def replace(match: re.Match) -> str:
            value = match.group(0)
            key = value if self.case_sensitive else value.casefold()
            canonical = self._replacements.get(key, value)
            if canonical != value:
                matches.append({"alias": value, "canonical": canonical})
            return canonical

        return self._pattern.sub(replace, text), matches
