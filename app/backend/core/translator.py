"""
核心翻譯管理器
負責管理 subprocess 執行與 SSE 事件流
"""

import asyncio
from collections import deque
import subprocess
import threading
import sys
import os
import re
import json
import uuid
import logging
import math
import time
import tempfile
from urllib.parse import parse_qsl, urlsplit
from typing import Dict, Any, AsyncGenerator, Optional, List, FrozenSet
from pathlib import Path
from backend.config import settings
from backend.core.cpu_asr_runtime import (
    HAAS_MODEL_ID,
    engine_fingerprint,
    cpu_asr_start_update_message,
    resolve_profile_python as _resolve_profile_python,
)
from backend.core.external_process import popen_external
from backend.core.process_lifecycle import assign_process, kill_process_tree, create_translation_job
from backend.core.logging_setup import resolve_log_dir, resolve_log_file, get_configured_log_level
from backend.core.portable_paths import apply_model_cache_environment

logger = logging.getLogger(__name__)

_SUBTITLE_EVENT_PREFIX = "__ST_SUBTITLE_EVENT__"
_ASR_READY_EVENT = "__ST_ASR_READY__"

_SENSITIVE_ARG_NAMES = {
    "--cookies",
    "--openai_api_key",
    "--openai_transcription_api_key",
    "--gemini_transcription_api_key",
    "--google_api_key",
    "--discord_webhook_url",
    "--telegram_token",
    "--telegram_chat_id",
    "--cqhttp_token",
    "--proxy",
    "--output_proxy",
    "--cqhttp_url",
    "--telegram_bot_token",
}


def _is_sensitive_arg(arg: str) -> bool:
    if not arg.startswith("-"):
        return False
    name = arg.split("=", 1)[0].lower()
    return name in _SENSITIVE_ARG_NAMES or bool(re.search(r"(?i)(?:webhook|telegram.*(?:token|chat)|proxy|cqhttp.*(?:url|token))", name))


def _redact_command_args(cmd: List[str]) -> List[str]:
    redacted: List[str] = []
    hide_next = False
    for arg in cmd:
        if re.match(r"(?i)^[a-z][a-z0-9+.-]*://", arg):
            try:
                parsed = urlsplit(arg)
                has_userinfo = "@" in parsed.netloc
            except (ValueError, AttributeError):
                has_userinfo = "@" in arg.split("/", 3)[2] if "/" in arg else False
            has_token_query = bool(re.search(r"(?i)(?:[?&](?:[^=&#]*(?:token|key|secret|auth|signature|sig)[^=&#]*)=)", arg))
            if has_userinfo or has_token_query:
                redacted.append("<redacted-url>")
                hide_next = False
                continue

        if hide_next:
            redacted.append("<redacted>")
            hide_next = False
            continue

        if _is_sensitive_arg(arg):
            if "=" in arg:
                redacted.append(arg.split("=", 1)[0] + "=<redacted>")
            else:
                redacted.append(arg)
                hide_next = True
            continue
        redacted.append(arg)

    return redacted


def _collect_command_secrets(cmd: List[str]) -> List[str]:
    secrets = set()
    hide_next = False
    for arg in cmd:
        if hide_next:
            secrets.add(arg)
            hide_next = False
        elif _is_sensitive_arg(arg):
            if "=" in arg:
                value = arg.split("=", 1)[1]
                if value:
                    secrets.add(value)
            else:
                hide_next = True

        if re.match(r"(?i)^[a-z][a-z0-9+.-]*://", arg):
            try:
                parsed = urlsplit(arg)
                if "@" in parsed.netloc:
                    userinfo = parsed.netloc.rsplit("@", 1)[0]
                    secrets.add(userinfo)
                    secrets.update(part for part in userinfo.split(":") if part)
                secrets.update(
                    value for key, value in parse_qsl(parsed.query, keep_blank_values=False)
                    if re.search(r"(?i)(?:token|key|secret|auth|signature|sig)", key) and value
                )
            except ValueError:
                pass
    for index, arg in enumerate(cmd):
        name, separator, value = arg.partition("=")
        if name == "--gemini_transcription_api_key":
            if not separator and index + 1 < len(cmd):
                value = cmd[index + 1]
            secrets.update(part.strip() for part in value.split(","))
    return sorted((secret for secret in secrets if secret), key=len, reverse=True)


def _redact_engine_output(line: str, secrets: List[str]) -> str:
    for secret in secrets:
        line = line.replace(secret, "<redacted>")
    return line


def _log_engine_output(level: str, line: str, secrets: List[str], prefix: str = "") -> None:
    safe_line = _redact_engine_output(line, secrets)
    getattr(logger, level)("%s%s", prefix, safe_line)


def _log_command_args(cmd: List[str]) -> None:
    from backend.core.config_secrets import mask_secrets

    source = cmd[-1] if cmd else ""
    kind = source if source in ("loopback", "process_audio", "device") else (
        "url" if "://" in source else "file")
    summary = {"source": kind, "cookies_present": "no", "glossary_entries": 0}
    for i, arg in enumerate(cmd):
        key, sep, value = arg.partition("=")
        if not sep:
            value = cmd[i + 1] if i + 1 < len(cmd) else ""
        if key == "--cookies":
            summary["cookies_present"] = "yes"
        elif key == "--translation_glossary":
            try:
                glossary = json.loads(value)
                if isinstance(glossary, (dict, list)):
                    summary["glossary_entries"] = len(glossary)
            except (ValueError, RecursionError):
                pass
        elif key in ("--model", "--gpt_model", "--gemini_model", "--sensevoice_model",
                     "--nemo_asr_model", "--qwen3_asr_model"):
            if re.fullmatch(r"[\w.-]{1,100}(/[\w.-]{1,100})?", value):
                summary[key[2:]] = value
        elif key in ("--beam_size", "--min_audio_length", "--max_audio_length", "--vad_threshold"):
            if re.fullmatch(r"\d{1,8}(?:\.\d{1,8})?", value):
                summary[key[2:]] = value
    logger.info("Engine options %s (other arguments <redacted>)", mask_secrets(summary))


def _diagnostic_status(line, recent, now, cmd):
    """Return a sanitized, rate-limited warning/error status event."""
    match = re.match(r'^\[(WARNING|ERROR)\]\s*(.*)$', line)
    if not match:
        return None
    level, message = match.group(1).lower(), match.group(2)
    for original, masked in zip(cmd, _redact_command_args(cmd)):
        if original and original != masked:
            message = message.replace(original, '<redacted>')
    # Free-text diagnostics can include signed URLs, proxy credentials or headers.
    message = re.sub(r'(?i)https?://\S+|socks[45]h?://\S+', '<redacted-url>', message)
    if re.search(r'(?i)(?:api[_ -]?key|token|cookie|authorization|password|secret)[\x22\x27]?\s*[=:]|\bBearer\s+|--[\w-]*(?:key|token|cookie|password|secret)\b', message):
        message = '診斷訊息含敏感欄位，內容已隱藏。'
    key = (level, message)
    if key in recent and now - recent[key] < 30:
        return None
    for old in list(recent):
        if now - recent[old] >= 30:
            del recent[old]
    recent[key] = now
    return {"type": "status", "data": {"message": message, "level": level}}


def _parse_structured_subtitle_event(line: str, *, with_end=False):
    start = line.find(_SUBTITLE_EVENT_PREFIX)
    if start < 0:
        return None
    start += len(_SUBTITLE_EVENT_PREFIX)
    while start < len(line) and line[start].isspace():
        start += 1
    payload, end = json.JSONDecoder().raw_decode(line, start)
    if not isinstance(payload, dict):
        raise ValueError("subtitle event payload must be an object")
    return (payload, end) if with_end else payload


def _split_stdout_line(line: str):
    """Yield ordinary text and decoded events in wire order. None resets traceback state."""
    cursor = search = 0
    while (start := line.find(_SUBTITLE_EVENT_PREFIX, search)) >= 0:
        search = start + len(_SUBTITLE_EVENT_PREFIX)
        if not line.startswith("{", search):
            continue
        try:
            payload, end = _parse_structured_subtitle_event(line[start:], with_end=True)
        except (ValueError, RecursionError) as exc:
            if line[cursor:start].strip() and not line.startswith('{"timestamp"', search):
                continue
            logger.warning(f"Invalid structured subtitle event: {exc}")
            payload = None
            search = line.find(_SUBTITLE_EVENT_PREFIX, search)
            if search < 0:
                search = len(line)
        else:
            if "timestamp" not in payload or "segment_id" not in payload:
                continue
            search = start + end
        if line[cursor:start].strip():
            yield line[cursor:start]
        yield payload
        cursor = search
    if not cursor or line[cursor:].strip():
        yield line[cursor:]


def _extract_latency_metrics(line: str) -> tuple[str, Dict[str, float]]:
    match = re.search(r'\s*\[Latency:\s*(.*?)\]\s*$', line)
    if not match:
        return line, {}

    key_map = {
        "ASR": "asr_latency_ms",
        "LLM": "llm_latency_ms",
        "Retry": "translation_retry_ms",
        "Queue": "translation_queue_latency_ms",
        "Total": "total_latency_ms",
    }
    metrics: Dict[str, float] = {}
    for label, value in re.findall(r'(ASR|LLM|Queue|Retry|Total)\s+([\d.]+)ms', match.group(1)):
        try:
            metrics[key_map[label]] = float(value)
        except ValueError:
            continue
    return line[:match.start()].rstrip(), metrics


def _apply_source_pythonpath(env: Dict[str, str], cwd: str) -> None:
    package_source = Path(cwd) / 'stream-translator-gpt'
    if not package_source.exists():
        return
    current = env.get('PYTHONPATH', '')
    parts = [str(package_source)]
    if current:
        parts.append(current)
    env['PYTHONPATH'] = os.pathsep.join(parts)


def _build_source_python_command(python_exe: str, cwd: str) -> List[str]:
    """Prefer the workspace translator package when running from source."""
    package_source = Path(cwd) / 'stream-translator-gpt'
    if not package_source.exists():
        return [python_exe, '-m', 'stream_translator_gpt']

    bootstrap = (
        "import runpy,sys;"
        f"sys.path.insert(0,{str(package_source)!r});"
        "runpy.run_module('stream_translator_gpt',run_name='__main__')"
    )
    return [python_exe, '-c', bootstrap]


def _extract_supported_cli_args(help_text: str) -> FrozenSet[str]:
    """從 `stream_translator_gpt --help` 輸出解析可用 CLI 參數。"""
    if not help_text:
        return frozenset()
    return frozenset(re.findall(r'--([a-zA-Z0-9_]+)', help_text))


_probe_cache_lock = threading.Lock()


def _probe_key(python_exe: str, cwd: str | None = None) -> str | None:
    try:
        python = Path(python_exe).resolve()
        stat = python.stat()
        source = Path(cwd) / 'stream-translator-gpt' if cwd is not None else None
        engine = (source / 'stream_translator_gpt' if source is not None and (source / 'stream_translator_gpt').is_dir()
                  else python.parent / 'Lib/site-packages/stream_translator_gpt')
        fingerprint = engine_fingerprint(engine)
        if fingerprint is None:
            return None
        key = [str(python), stat.st_size, stat.st_mtime_ns, str(engine.resolve()), fingerprint]
        version_path = python.parent / 'runtime-version.json'
        if cwd is None or version_path.exists():
            version = version_path.stat()
            key.extend([version.st_size, version.st_mtime_ns])
        if cwd is None:
            sherpa_fingerprint = engine_fingerprint(python.parent / 'Lib/site-packages/sherpa_onnx')
            if sherpa_fingerprint is None:
                return None
            key.append(sherpa_fingerprint)
            runtime_files = sorted(
                [*python.parent.glob('python*._pth'), *python.parent.glob('python3*.dll')],
                key=lambda path: path.name,
            )
            for path in runtime_files:
                runtime_stat = path.stat()
                key.append([path.name, runtime_stat.st_size, runtime_stat.st_mtime_ns])
        return json.dumps(key)
    except OSError:
        return None


def _read_probe_cache() -> dict:
    try:
        data = json.loads((resolve_log_dir() / 'engine_probe_cache.json').read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def _cached_probe(key: str | None):
    if key is None:
        return None
    with _probe_cache_lock:
        return _read_probe_cache().get(key)


def _store_probe(key: str | None, value) -> None:
    if key is None:
        return
    temporary = None
    try:
        with _probe_cache_lock:
            data = _read_probe_cache()
            data.pop(key, None)
            data[key] = value
            data = dict(list(data.items())[-16:])
            directory = resolve_log_dir()
            directory.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=directory,
                                             prefix='engine_probe_cache.', suffix='.tmp', delete=False) as handle:
                temporary = handle.name
                json.dump(data, handle, ensure_ascii=False)
            os.replace(temporary, directory / 'engine_probe_cache.json')
    except (OSError, ValueError):
        logger.debug('Unable to persist engine probe cache', exc_info=True)
    finally:
        if temporary is not None:
            try:
                Path(temporary).unlink(missing_ok=True)
            except OSError:
                pass


def _engine_stderr_level(line: str) -> str:
    if line.startswith(('[DEBUG]', '[Assembler]', '[FAMILY OPTIMIZER]', '[HY-MT2 OPTIMIZER]')):
        return 'debug'
    if line.startswith('[INFO]'):
        return 'info'
    if line.startswith('[WARNING]'):
        return 'warning'
    return 'error'


def _validate_cpu_asr_runtime(python_exe: str, *, timeout: float = 30) -> None:
    """Fail early when a portable sidecar has been overwritten by another Python."""
    key = _probe_key(python_exe)
    if _cached_probe(key) is True:
        return
    runtime_root = str(Path(python_exe).resolve().parent)
    probe = (
        "import glob, pathlib, sherpa_onnx, stream_translator_gpt.main, sys; "
        "from pathlib import Path; "
        "root=Path(sys.executable).resolve().parent; "
        "paths=[Path(pathlib.__file__).resolve(), Path(glob.__file__).resolve()]; "
        "assert all(root == p.parent or root in p.parents for p in paths), paths"
    )
    try:
        result = subprocess.run(
            [python_exe, "-I", "-c", probe],
            cwd=runtime_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except Exception as exc:
        raise RuntimeError(
            "CPU ASR sidecar 無法啟動；請到「執行環境管理」重新安裝與目前版本相符的 sherpa-onnx CPU sidecar。"
        ) from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()[-1:] or ["unknown runtime error"]
        raise RuntimeError(
            "CPU ASR sidecar Runtime 已損壞或被其他 Python 覆蓋；請到「執行環境管理」重新安裝與目前版本相符的 sherpa-onnx CPU sidecar。 "
            + detail[0][-240:]
        )
    _store_probe(key, True)


def _obsolete_extract_supported_cli_args(help_text: str) -> FrozenSet[str]:
    """從 `stream_translator_gpt --help` 輸出解析可用 CLI 參數。"""
    if not help_text:
        return frozenset()
    return frozenset(re.findall(r'--([a-zA-Z0-9_]+)', help_text))


def _obsolete_resolve_profile_python(runtime_profile: str | None) -> Optional[str]:
    profile = (runtime_profile or "").strip().lower()
    candidates: List[Path] = []
    if getattr(sys, 'frozen', False):
        candidates.append(Path(sys.executable).parent / '_runtime' / 'python.exe')
    if profile:
        candidates.append(settings.BASE_DIR / 'build-runtime-cache' / f'{profile}-runtime' / 'python.exe')
    env_python = os.environ.get('STREAM_TRANSLATOR_BUILD_PYTHON')
    if env_python:
        candidates.append(Path(env_python))

    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return None


def _get_supported_cli_args(python_exe: str, cwd: str, *, refresh: bool = False) -> Optional[FrozenSet[str]]:
    """偵測目前 Python 執行環境中的 stream_translator_gpt 支援哪些 CLI 參數。"""
    key = _probe_key(python_exe, cwd)
    cached = None if refresh else _cached_probe(key)
    if isinstance(cached, list) and cached and all(isinstance(arg, str) for arg in cached):
        return frozenset(cached)
    started = time.monotonic()
    env = apply_model_cache_environment()
    _apply_source_pythonpath(env, cwd)
    env['PYTHONIOENCODING'] = 'utf-8'
    env['PYTHONUTF8'] = '1'
    env['PYTHONUNBUFFERED'] = '1'

    try:
        result = subprocess.run(
            [*_build_source_python_command(python_exe, cwd), '--help'],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=env,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=45,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        )
    except Exception as exc:
        logger.info("Engine CLI probe took %.2f seconds", time.monotonic() - started)
        logger.warning(f"無法偵測 stream_translator_gpt CLI 參數，將使用內建白名單: {exc}")
        return None

    logger.info("Engine CLI probe took %.2f seconds", time.monotonic() - started)
    help_text = '\n'.join(part for part in (result.stdout, result.stderr) if part)
    supported_args = _extract_supported_cli_args(help_text)
    if supported_args:
        if result.returncode == 0:
            _store_probe(key, sorted(supported_args))
        logger.info(f"偵測到 stream_translator_gpt CLI 參數 {len(supported_args)} 個")
        return supported_args

    logger.warning("stream_translator_gpt --help 未回傳可解析的參數，將使用內建白名單")
    return None


class _SubtitleSummary:
    """Count emitted events; percentiles use linear interpolation between samples."""

    fields = (("total_latency_ms", "total_ms"), ("asr_latency_ms", "asr_ms"),
              ("llm_latency_ms", "llm_ms"), ("translation_queue_latency_ms", "queue_ms"))

    def __init__(self, task_id, clock=time.monotonic, on_slow=None, lock=None):
        self.on_slow = on_slow
        self.task_id = task_id
        self.clock = clock
        self.started = self.last_subtitle = clock()
        self.failures = self.skips = self.drops = 0
        self.stop_timer = threading.Event()
        self.timer_active = False
        self.on_skip = None
        self.count = self.total = 0
        self.samples = {key: [] for key, _ in self.fields}
        self.seen = set()
        self.sampled = set()
        self.previous_seen = set()
        self.previous_sampled = set()
        self.finished = False
        self.lock = lock or threading.RLock()

    @staticmethod
    def percentile(values, fraction):
        ordered = sorted(values)
        index = (len(ordered) - 1) * fraction
        lower = int(index)
        upper = min(lower + 1, len(ordered) - 1)
        return ordered[lower] + (ordered[upper] - ordered[lower]) * (index - lower)

    def start_timer(self):
        def monitor():
            while not self.stop_timer.wait(max(0, self.started + 60 - self.clock())):
                with self.lock:
                    if self.finished:
                        return
                    self._advance(self.clock(), timer=True)

        self.timer_active = True
        threading.Thread(target=monitor, daemon=True).start()

    def _advance(self, now, timer=False):
        if now - self.started < 60:
            return
        if timer or self.count or self.drops:
            self._emit()
        self.previous_seen, self.seen = self.seen, set()
        self.previous_sampled, self.sampled = self.sampled, set()
        if now - self.started >= 120:
            self.previous_seen.clear()
            self.previous_sampled.clear()
        self.started = now

    def report_drops(self, count):
        with self.lock:
            self.drops += count

    def _emit(self, final=False):
        window = "final" if final else "60s"
        parts = [f"[Summary] task={self.task_id} {window}: subtitles={self.count}"]
        asr_p95 = None
        for key, label in self.fields:
            values = self.samples[key]
            if values:
                stats = []
                if key == "total_latency_ms":
                    stats.append(f"p50={self.percentile(values, 0.5):.1f}")
                p95 = self.percentile(values, 0.95)
                if key == "asr_latency_ms":
                    asr_p95 = p95
                stats.append(f"p95={p95:.1f}")
                parts.append(f"{label} {' '.join(stats)}")
        if final:
            parts.append(f"task_total={self.total}")
        parts.append(f"translation_failures={self.failures} translation_skips={self.skips}")
        if self.drops:
            parts.append(f"asr_drops={self.drops}")
        if not self.samples["total_latency_ms"]:
            parts.append("total_ms p50=n/a p95=n/a")
        idle = int(self.clock() - self.last_subtitle)
        if idle >= 60:
            parts.append(f"no subtitles for {idle} s")
        logger.info("%s", " ".join(parts))
        self.failures = self.skips = self.drops = 0
        if not final and self.on_slow and self.count >= 10 and asr_p95 is not None and asr_p95 > 1000:
            self.on_slow(round(asr_p95))
        self.count = 0
        self.samples = {key: [] for key, _ in self.fields}

    def add(self, data, *, defer_skip=False):
        skip = None
        with self.lock:
            if self.finished:
                return
            now = self.clock()
            if not self.timer_active:
                self._advance(now)
            # One subtitle is sent again when its translation arrives; count it once
            # and take each latency field once per subtitle.
            segment = data.get("segment_id")
            if segment is None:
                segment = data.get("timestamp") or None
            if segment is None or segment not in self.seen and segment not in self.previous_seen:
                if segment is not None:
                    self.seen.add(segment)
                self.count += 1
                self.total += 1
                self.last_subtitle = now
            status = data.get("translation_status")
            outcome = ("outcome", segment)
            if status in ("failed", "timeout", "skipped") and (
                    segment is None or outcome not in self.sampled and outcome not in self.previous_sampled):
                if segment is not None:
                    self.sampled.add(outcome)
                # Backlog and circuit skips are exported as failures without an LLM call.
                if status != "failed" or ("llm_latency_ms" in data and data["llm_latency_ms"] is None):
                    self.skips += 1
                    if self.on_skip:
                        skip = (self.on_skip, "timeout" if status == "timeout" else "skipped")
                else:
                    self.failures += 1
            for key, _ in self.fields:
                value = data.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                    if segment is not None:
                        if (key, segment) in self.sampled or (key, segment) in self.previous_sampled:
                            continue
                        self.sampled.add((key, segment))
                    self.samples[key].append(value)
        if defer_skip:
            return skip
        if skip:
            skip[0](data, skip[1])

    def finish(self):
        with self.lock:
            if not self.finished:
                self.stop_timer.set()
                self._emit(final=True)
                self.finished = True


def _write_engine_stderr(log_path, line, safe_line):
    if _engine_stderr_level(line) == "debug" and not logging.getLogger().isEnabledFor(logging.DEBUG):
        return
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(safe_line + "\n")


class _SubscriberQueue(asyncio.Queue):
    drops = 0
    last_warning = float("-inf")

    def enqueue_bounded(self, event):
        if self.full():
            self.drops += 1
            now = time.monotonic()
            if now - self.last_warning >= 10:
                logger.warning("Subscriber %x dropped %d events", id(self), self.drops)
                self.last_warning = now
            # Keep control events in FIFO order while shedding stale subtitles.
            for index, pending in enumerate(self._queue):
                if pending["type"] not in ("status", "error"):
                    break
            else:
                if event["type"] not in ("status", "error"):
                    return
                # Only control events remain. Supersede the oldest nonterminal
                # update so a final completion or error can still be delivered.
                for index, pending in enumerate(self._queue):
                    if (pending["type"] == "status"
                            and pending["data"].get("status") not in ("completed", "error")):
                        break
                else:
                    index = 0
            del self._queue[index]
            self.task_done()
        self.put_nowait(event)


class TranslationContext:
    """翻譯執行上下文"""
    
    def __init__(self, config: Dict[str, Any], task_id: str):
        self.config = config
        self.task_id = task_id
        self._slow_sent = False
        self._summary = _SubtitleSummary(task_id, on_slow=self._notify_slow)
        # Summary callbacks can re-enter _broadcast from the timer or reader.
        self._subscriber_lock = self._summary.lock
        self.process = None
        self.process_job = None
        self.running = False
        self.asr_ready = False
        self._stop_requested = False
        self._startup_task = None
        self._wait_thread = None
        self._subscribers = {}
        self._history = deque(maxlen=64)
        self._terminal = None
        self._last_seq = self._sse_id = 0

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._last_timestamp = None
        
    @property
    def stop_requested(self):
        return self._stop_requested

    async def start(self):
        """啟動翻譯任務"""
        if self.running:
            return
            
        self._summary = _SubtitleSummary(self.task_id, on_slow=self._notify_slow,
                                         lock=self._subscriber_lock)
        self._terminal = None
        self._history.clear()
        self._last_seq = self._sse_id = 0
        self.running = True
        self.asr_ready = False
        self._stop_requested = False
        self._loop = asyncio.get_running_loop()
        
        # 啟動後台處理任務
        self._summary.start_timer()
        self._startup_task = asyncio.create_task(self._process_loop())

    def _subscribe(self, since=None) -> asyncio.Queue:
        """建立並返回此連線專屬的 Queue"""
        q = _SubscriberQueue(maxsize=256)
        with self._subscriber_lock:
            if self._history:
                since = since if since is not None else 0
                if since < self._history[0]["id"] - 1:
                    q.put_nowait({"type": "status", "data": {
                        "code": "replay_gap", "missing": self._history[0]["id"] - since - 1}})
                for event in self._history:
                    if event["id"] > since:
                        q.put_nowait(event)
            if self._terminal:
                q.enqueue_bounded(self._terminal)
            else:
                self._subscribers[q] = asyncio.get_running_loop()
        return q

    def _unsubscribe(self, q: asyncio.Queue):
        """移除此連線的 Queue"""
        with self._subscriber_lock:
            self._subscribers.pop(q, None)

    def _notify_slow(self, p95):
        model = self.config.get('nemo_asr_model') or self.config.get('model')
        from backend.core.runtime_profiles import effective_asr_compute_backend
        backend = effective_asr_compute_backend(
            self.config.get('asr_compute_backend'), self.config.get('runtime_profile'))
        if (self._slow_sent or backend != 'cpu'
                or not self.config.get('use_nemo_asr')
                or model not in ('CohereLabs/cohere-transcribe-2.0', HAAS_MODEL_ID)):
            return
        self._slow_sent = True
        logger.info("Slow CPU ASR task=%s model=%s p95=%d ms", self.task_id, model, p95)
        self._broadcast({"type": "status", "data": {"asr_slow": {
            "p95_ms": p95, "model": model, "suggested_model": "CohereLabs/cohere-transcribe-2.0-nano",
        }}})

    def _broadcast(self, event: dict):
        """將事件廣播給所有訂閱者（從任意執行緒呼叫）"""
        skip = None
        with self._subscriber_lock:
            if self._terminal:
                return
            is_provisional = (
                event.get("type") == "subtitle"
                and event["data"].get("state") in ("provisional", "cancelled")
            )
            if event.get("type") == "subtitle" and not is_provisional:
                try:
                    skip = self._summary.add(event["data"], defer_skip=True)
                except Exception:
                    logger.debug("Subtitle summary update failed", exc_info=True)
            terminal = event["type"] == "status" and event["data"].get("status") in ("completed", "error")
            if event["type"] == "subtitle":
                seq = event["data"].get("event_seq")
                if type(seq) is int:
                    if seq > self._last_seq + 1:
                        logger.warning("Task %s subtitle event_seq gap %d..%d",
                                       self.task_id, self._last_seq + 1, seq - 1)
                    if seq > self._last_seq:
                        self._last_seq = seq
                    else:
                        logger.warning("Task %s subtitle event_seq %s: %d after %d", self.task_id,
                                       "duplicate" if seq == self._last_seq else "regression",
                                       seq, self._last_seq)
                if not is_provisional:
                    self._sse_id += 1
                    event = dict(event, id=self._sse_id)
                    self._history.append(event)
            if terminal:
                self._terminal = event
                self.running = self.asr_ready = False
            for q, sub_loop in tuple(self._subscribers.items()):
                try:
                    sub_loop.call_soon_threadsafe(q.enqueue_bounded, event)
                except RuntimeError:
                    if not sub_loop.is_closed():
                        raise
                    self._subscribers.pop(q, None)
            if terminal:
                self._summary.finish()
        if skip:
            try:
                callback, status = skip
                callback(event["data"], status)
            except Exception:
                logger.debug("Skip trace failed", exc_info=True)

    def _build_command(self) -> List[str]:
        """構建 subprocess 命令行參數"""
        # 檢查是否在打包環境中
        is_frozen = getattr(sys, 'frozen', False)
        cwd = str(settings.BASE_DIR.parent)
        profile = str(self.config.get('runtime_profile') or '')
        compute = str(self.config.get('asr_compute_backend') or 'auto').lower()
        if self.config.get('use_gemini_transcription_api'):
            # Cloud ASR uses the profile runtime, never the optional CPU sidecar.
            compute = 'cpu' if profile == 'cpu' else 'gpu'
        profile_python = _resolve_profile_python(profile, compute)
        if profile_python:
            logger.info(f"Using runtime profile Python: {profile_python}")
            if is_frozen and compute == 'cpu':
                from backend.core.cpu_asr_runtime import sidecar_engine_mismatch_message
                mismatch = sidecar_engine_mismatch_message(
                    self.config.get('runtime_profile'), self.config.get('asr_compute_backend'))
                if mismatch:
                    raise RuntimeError(mismatch)
                update_message = cpu_asr_start_update_message(self.config)
                if update_message:
                    raise RuntimeError(update_message)
                _validate_cpu_asr_runtime(profile_python)
            cmd = _build_source_python_command(profile_python, cwd)
        elif is_frozen:
            if compute == 'cpu':
                raise RuntimeError(
                    "CPU ASR sidecar is not installed. Install the optional sherpa-onnx CPU ASR runtime "
                    "or select GPU ASR in transcription settings."
                )
            # 打包環境：直接使用 Python，因為 stream_translator_gpt 已包含在 exe 中
            # 我們需要找到原始的 stream-translator-gpt 安裝
            base_dir = Path(sys.executable).parent
            # 在打包環境中，使用系統 Python 或 venv Python
            python_exe = None
            
            # 嘗試多個可能的 Python 路徑
            possible_pythons = [
                base_dir / '_runtime' / 'python.exe',  # 優先：打包的可攜式 Python 環境
                base_dir.parent.parent / 'venv' / 'Scripts' / 'python.exe',  # ui2/venv
                base_dir.parent.parent / 'stream-translator-gpt' / 'venv' / 'Scripts' / 'python.exe',
                Path(sys.executable).parent / 'python.exe',  # 打包目錄中的 python
            ]
            
            # 添加系統 Python
            import shutil
            system_python = shutil.which('python')
            if system_python:
                possible_pythons.append(Path(system_python))
            
            for py_path in possible_pythons:
                if py_path.exists():
                    python_exe = str(py_path)
                    label = "_runtime (bundled)" if py_path.name == "python.exe" and "_runtime" in str(py_path) else str(py_path)
                    logger.info(f"Found Python at: {python_exe} [{label}]")
                    break
            
            if not python_exe:
                # 最後嘗試：使用系統 python 命令
                python_exe = 'python'
                logger.warning("No Python executable found, using 'python' command")
            
            cmd = [python_exe, '-m', 'stream_translator_gpt']
        else:
            # 開發環境：使用當前 Python 解釋器
            cmd = [sys.executable, '-m', 'stream_translator_gpt']

        app_only_args = frozenset({
            'backend', 'cpu_asr_threads', 'haas_p4t', 'family_optimizer_auto', 'loopback', 'use_loopback',
        })
        argument_aliases = {
            'gpt_base_url': 'openai_base_url',
            'gemini_base_url': 'google_base_url',
            'whisper_filters': 'transcription_filters',
        }
        allowed_args = {
            'proxy', 'openai_api_key', 'google_api_key', 'format', 'list_format', 'cookies',
            'input_proxy', 'device_index', 'list_devices', 'device_recording_interval',
            'process_id', 'process_start_time',
            'runtime_profile', 'asr_compute_backend', 'runtime_device_policy', 'runtime_allow_integrated_gpu',
            'min_audio_length', 'max_audio_length', 'target_audio_length',
            'continuous_no_speech_threshold', 'disable_dynamic_no_speech_threshold',
            'prefix_retention_length', 'vad_threshold', 'disable_dynamic_vad_threshold',
            'disable_vad', 'vad_every_n_frames',
            'audio_preprocess', 'disable_audio_agc', 'audio_agc_max_gain_db', 'audio_highpass',
            'model', 'language',
            'use_gemini_transcription_api', 'gemini_transcription_model', 'gemini_transcription_api_key',
            'gemini_transcription_base_url', 'gemini_transcription_vocabulary',
            'use_openai_transcription_api', 'use_qwen3_asr', 'openai_transcription_model', 'openai_transcription_api_key', 'whisper_filters',
            'transcription_initial_prompt', 'disable_transcription_context', 'qwen3_context',
            'qwen3_load_in_4bit', 'qwen3_dtype', 'qwen3_rms_threshold',
            'asr_corrections_enabled', 'asr_correction_log_enabled', 'asr_correction_learning_enabled',
            'asr_correction_rules', 'asr_corrections_case_sensitive',
            'gpt_model', 'gemini_model', 'translation_prompt', 'translation_glossary',
            'translation_target_language',
            'translation_glossary_audit_enabled', 'contextual_disambiguation', 'translation_history_size',
            'translation_timeout', 'gpt_base_url', 'gemini_base_url', 'processing_proxy',
            'translation_model_family', 'translation_output_format',
            'translation_max_concurrency', 'translation_max_output_tokens',
            'hy_mt2_native_mt3', 'hy_mt2_optimizer_enabled', 'hy_mt2_context_window',
            'hy_mt2_max_context_chars', 'hy_mt2_max_terms', 'hy_mt2_style', 'hy_mt2_debug',
            'hy_mt2_aliases',
            'hy_mt2_preferences',
            'hy_mt2_style_text',
            'hy_mt2_glossary_folder',
            'index_translate_optimizer_enabled', 'index_translate_context_window',
            'index_translate_max_context_chars', 'index_translate_max_terms', 'index_translate_style', 'index_translate_debug',
            'index_translate_aliases',
            'index_translate_preferences',
            'index_translate_style_text',
            'index_translate_glossary_folder',
            'disable_paired_subtitle_mode', 'translation_provider',
            'disable_asr_overlap_deduplication', 'disable_subtitle_assembler',
            'provisional_translation_mode', 'early_partial_asr_enabled', 'early_partial_trigger_s',
            'startup_audio_buffer_mode',
            'subtitle_assembler_wait_ms', 'subtitle_assembler_max_duration',
            'subtitle_assembler_gap_threshold',
            'ja_punct_enabled', 'ja_punct_model_dir', 'disable_ja_filler_guard', 'asr_no_punctuation',
            'use_json_result', 'retry_if_translation_fails', 'output_timestamps',
            'show_latency_log', 'emit_json_events',
            'hide_transcribe_result', 'output_proxy', 'output_file_path', 'cqhttp_url',
            'cqhttp_token', 'discord_webhook_url', 'telegram_token', 'telegram_chat_id',
            'vad_backend', 'firered_vad_model_path', 'preload_asr_model', 'keep_asr_loaded',
            'slicing_mode', 'omnivad_smooth_window_size', 'omnivad_pad_start_frame',
            'omnivad_min_speech_frame', 'omnivad_max_speech_frame', 'omnivad_min_silence_frame',
            'omnivad_threshold',
            'omnivad_adaptive_cut_enabled', 'omnivad_adaptive_cut_max_audio_length',
            'omnivad_adaptive_cut_depth_db', 'disable_subtitle_assembler_skip_idle_wait',
            'realtime_processing',
            'use_hf_asr', 'use_nemo_asr', 'nemo_asr_model', 'nemo_asr_device', 'nemo_asr_decoding', 'nemo_asr_dtype',
            'use_sensevoice_asr', 'sensevoice_model', 'sensevoice_device',
            'qwen3_asr_model', 'qwen3_asr_dtype', 'qwen3_asr_device_map', 'qwen3_asr_max_new_tokens',
            'qwen3_asr_quantization', 'qwen3_asr_bnb_4bit_quant_type', 'qwen3_asr_bnb_4bit_use_double_quant'
        }

        runtime_supported_args = _get_supported_cli_args(cmd[0], cwd)
        if self.config.get('url') == 'process_audio':
            required_process_args = {'process_id', 'process_start_time'}
            if not runtime_supported_args or not required_process_args.issubset(runtime_supported_args):
                runtime_supported_args = _get_supported_cli_args(cmd[0], cwd, refresh=True)
            if not runtime_supported_args or not required_process_args.issubset(runtime_supported_args):
                raise RuntimeError('目前選用的音訊執行環境不支援指定程式收音，請更新或重建執行環境。')
        required_backend_args = {
            key for key in (
                'use_qwen3_asr',
                'use_sensevoice_asr',
                'use_nemo_asr',
                'use_hf_asr',
                'use_openai_transcription_api',
                'use_gemini_transcription_api',
            )
            if self.config.get(key)
        }
        if runtime_supported_args and not required_backend_args.issubset(runtime_supported_args):
            # The selected runtime may have been refreshed while the backend stays open.
            # Re-probe once so a stale --help cache can never silently switch ASR engines.
            runtime_supported_args = _get_supported_cli_args(cmd[0], cwd, refresh=True)
        missing_backend_args = (
            required_backend_args - runtime_supported_args
            if runtime_supported_args
            else set()
        )
        if missing_backend_args:
            missing = ', '.join(sorted(missing_backend_args))
            raise RuntimeError(
                f"Selected ASR backend is not supported by the active runtime ({missing}). "
                "Update or rebuild the runtime before starting translation."
            )
        if runtime_supported_args:
            unsupported_runtime_args = sorted(allowed_args - runtime_supported_args)
            if unsupported_runtime_args:
                logger.info(
                    "目前 stream_translator_gpt runtime 不支援部分參數，將自動略過: %s",
                    ', '.join(unsupported_runtime_args)
                )
            allowed_args = {
                key for key in allowed_args
                if key in runtime_supported_args
                or argument_aliases.get(key) in runtime_supported_args
            }
        
        # 複製配置以避免修改原始字典
        config_copy = self.config.copy()
        config_copy.pop('keep_asr_loaded', None)
        url = config_copy.pop('url', '')
        from backend.core.ja_punct_addon_installer import is_installed as is_ja_punct_addon_installed

        ja_punct_args = {'ja_punct_enabled', 'ja_punct_model_dir', 'disable_ja_filler_guard', 'asr_no_punctuation'}
        # Skip the optional flags if this runtime's CLI could not be probed.
        allowed_args -= ja_punct_args - (runtime_supported_args or set())
        # The child resolves the model directory from the verified add-on environment.
        config_copy.pop('ja_punct_model_dir', None)
        use_ja_punct_addon = (
            config_copy.get('ja_punct_enabled') is True
            and config_copy.get('asr_no_punctuation') is True
            and is_ja_punct_addon_installed()
        )
        runtime_supports_ja_punct = 'ja_punct_enabled' in allowed_args
        if use_ja_punct_addon and not runtime_supports_ja_punct:
            logger.info("Active runtime does not support --ja_punct_enabled. Skipping external Japanese punctuation.")
        if not (use_ja_punct_addon and runtime_supports_ja_punct):
            config_copy.pop('ja_punct_enabled', None)
        
        # 添加所有配置參數
        for key, value in sorted(config_copy.items()):
            if key in app_only_args:
                logger.debug(f"Ignoring app-only config key: {key}")
                continue
            if key not in allowed_args:
                logger.warning(f"Skipping unsupported CLI arg: {key}")
                continue
            # 跳過空值
            if value is None or value == '' or value == {}:
                continue

            # Convert arg name
            arg_key = key
            if key in argument_aliases and runtime_supported_args:
                new_arg = argument_aliases[key]
                if new_arg in runtime_supported_args:
                    arg_key = new_arg
            arg_name = f'--{arg_key}'
            
            # Boolean handling
            if isinstance(value, bool):
                if value:
                    cmd.append(arg_name)
            # List handling
            elif isinstance(value, list):
                if value:  # 非空列表
                    cmd.extend([arg_name, ','.join(str(v) for v in value)])
                elif key == 'whisper_filters':
                    cmd.extend([arg_name, 'none'])
            # Normal value
            else:
                str_value = str(value).strip()  # 移除前後空格
                # 跳過空字串
                if str_value:
                    cmd.extend([arg_name, str_value])
        
        # URL as positional arg (last)
        if url:
            cmd.append(url)
            
        return cmd

    def _build_command_args(self) -> List[str]:
        return self._build_command()

    async def _process_loop(self):
        """主處理循環：啟動進程並讀取輸出（使用 threading 避免 Windows asyncio 問題）"""
        # A stop may arrive before the task scheduled by start() gets a turn.
        # Do not launch a capture subprocess after that stop has completed.
        if self.stop_requested:
            return
        try:
            cmd = await asyncio.to_thread(self._build_command_args)
            if not self.running or self._stop_requested:
                return
            command_secrets = _collect_command_secrets(cmd)
            
            # 計算工作目錄 (floatwindow root)
            cwd = settings.BASE_DIR.parent
            
            # 設定環境變數
            env = apply_model_cache_environment()
            mode = self.config.get('haas_p4t', 'adjacent')
            env['STREAM_TRANSLATOR_HAAS_P4T'] = mode if mode in ('off', 'adjacent', 'full') else 'adjacent'
            threads = self.config.get('cpu_asr_threads', 0)
            # override_config on /api/translation/start skips config normalization.
            if type(threads) is int and 0 < threads <= 32:
                env['SHERPA_ONNX_NUM_THREADS'] = str(threads)
            _apply_source_pythonpath(env, str(cwd))
            env['STREAM_TRANSLATOR_ASR_CORRECTION_LOG_DIR'] = os.environ.get('STREAM_TRANSLATOR_ASR_CORRECTION_LOG_DIR', '').strip() or str(resolve_log_dir())
            env['STREAM_TRANSLATOR_TERM_CANDIDATE_PATH'] = str(Path(env['STREAM_TRANSLATOR_ASR_CORRECTION_LOG_DIR']) / 'glossary_term_candidates.json')
            from backend.core.reading_addon_installer import apply_reading_addon_environment
            apply_reading_addon_environment(env)
            from backend.core.ja_punct_addon_installer import apply_ja_punct_addon_environment
            await asyncio.to_thread(apply_ja_punct_addon_environment, env)
            if '--ja_punct_enabled' not in cmd:
                env.pop('STREAM_TRANSLATOR_JA_PUNCT_DIR', None)
            elif 'STREAM_TRANSLATOR_JA_PUNCT_DIR' not in env:
                # The add-on may have been removed since the command was built.
                cmd.remove('--ja_punct_enabled')
            from backend.core.ytdlp_addon import apply_ytdlp_addon_environment
            await asyncio.to_thread(apply_ytdlp_addon_environment, env)
            env['STREAM_TRANSLATOR_LOG_DIR'] = str(resolve_log_dir())
            # Child environment changes apply from the next task start.
            level = get_configured_log_level()
            if level <= logging.INFO:
                env['STREAM_TRANSLATOR_REQUEST_LOG'] = '1' if level == logging.DEBUG else 'info'

                def trace_skip(data, status):
                    from stream_translator_gpt.request_log import log_skip
                    log_skip(env['STREAM_TRANSLATOR_LOG_DIR'], data.get("segment_id"),
                             status, data.get("translation_queue_latency_ms"))

                self._summary.on_skip = trace_skip
            else:
                env.pop('STREAM_TRANSLATOR_REQUEST_LOG', None)
            env['PYTHONIOENCODING'] = 'utf-8'
            env['PYTHONUTF8'] = '1'
            env['PYTHONUNBUFFERED'] = '1'

            # 注入打包的 ffmpeg 到 PATH（確保子程序能找到 ffmpeg.exe）
            if getattr(sys, 'frozen', False):
                _base_dir = Path(sys.executable).parent
                _ffmpeg_bin = _base_dir / 'ffmpeg' / 'bin'
                if _ffmpeg_bin.exists():
                    env['PATH'] = str(_ffmpeg_bin) + os.pathsep + env.get('PATH', '')
                    logger.info(f"Injected ffmpeg PATH: {_ffmpeg_bin}")
            
            # 使用同步 subprocess.Popen (避免 Windows asyncio subprocess 問題)
            logger.info(f"Creating subprocess with {len(cmd)} arguments")
            logger.info(f"Working directory: {cwd}")
            
            # 記錄啟動摘要
            _log_command_args(cmd)
            
            env["STREAM_TRANSLATOR_STOP_ON_EOF"] = "1"
            if "--emit_json_events" in cmd:
                env["STREAM_TRANSLATOR_STRUCTURED_ORIGINAL"] = "1"
            # No await between this check and assigning the subprocess.
            if not self.running or self._stop_requested:
                return

            try:
                creationflags = 0
                if os.name == 'nt':
                    creationflags = subprocess.CREATE_NO_WINDOW | 0x00000200 # CREATE_NEW_PROCESS_GROUP
                # The frozen GUI pins its bundled Qt directory with both
                # PATH and SetDllDirectoryW.  Do not pass those DLL search
                # overrides to the separate Python/ASR runtime: PyTorch can
                # otherwise resolve an incompatible bundled DLL and fail
                # while importing c10.dll (WinError 1114).
                self.process = popen_external(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=str(cwd),
                    env=env,
                    bufsize=1,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                    creationflags=creationflags
                )
                assign_process(self.process)
                self.process_job = create_translation_job(self.process)
                logger.info(f"Subprocess created successfully, PID: {self.process.pid}")
            except FileNotFoundError as e:
                logger.error(f"Failed to create subprocess - File not found: {e}")
                raise
            except Exception as e:
                import traceback
                logger.error(f"Failed to create subprocess: {type(e).__name__}: {e}")
                logger.error(f"Traceback: {traceback.format_exc()}")
                raise
            
            self._broadcast({
                "type": "status", 
                "data": {"status": "running", "pid": self.process.pid}
            })
            logger.info(f"Status event broadcast: running (PID: {self.process.pid})")
            
            # 獲取當前 event loop 已在 start() 中儲存
            loop = self._loop
            
            # 讀取 stderr 的線程
            def read_stderr():
                log_path = resolve_log_file("translator_stderr")
                try:
                    for line in self.process.stderr:
                        line = line.strip()
                        if line:
                            if line.startswith("[INFO] ASR drops last 60s:"):
                                self._summary.report_drops(sum(map(int, re.findall(r"=(\d+)", line))))
                            safe_line = _redact_engine_output(line, command_secrets)
                            if self.stop_requested and (
                                "exited with code" in safe_line.lower()
                                or "broken pipe" in safe_line.lower()
                            ):
                                _log_engine_output("info", line, command_secrets, "[STDERR] ")
                            else:
                                _log_engine_output(_engine_stderr_level(line), line, command_secrets, "[STDERR] ")
                            try:
                                _write_engine_stderr(log_path, line, safe_line)
                            except Exception as file_err:
                                logger.error(f"Stderr log write error: {file_err}")
                except Exception as e:
                    logger.error(f"Stderr read error: {e}")
            
            stderr_thread = threading.Thread(target=read_stderr, daemon=True)
            stderr_thread.start()
            
            # 使用線程讀取 stdout(避免阻塞 event loop)
            def read_output():
                import time
                pending_subtitles = {}  # timestamp -> dict
                diagnostic_messages = {}
                structured_timestamps = {}
                stdout_traceback = 0
                hide_transcribe_result = self.config.get('output_notification', {}).get('hide_transcribe_result', False)

                def stdout_pieces():
                    for line in self.process.stdout:
                        line = line.rstrip("\r\n")
                        if not line.strip():
                            yield None, False
                            continue
                        is_translation = '\033[1m' in line
                        clean_line = re.sub(r'\x1b\[[0-9;]*m', '', line)
                        if _SUBTITLE_EVENT_PREFIX in clean_line:
                            for piece in _split_stdout_line(clean_line):
                                yield piece, is_translation
                        else:
                            yield clean_line, is_translation

                try:
                    for clean_line, is_translation in stdout_pieces():
                        if clean_line is None:
                            stdout_traceback = 0
                            continue
                        if isinstance(clean_line, dict):
                            stdout_traceback = 0
                            data = clean_line
                            timestamp = str(data.get("timestamp") or "")
                            if timestamp:
                                now = time.time()
                                # JSON-only runs never reach the legacy text cleanup.
                                while structured_timestamps:
                                    oldest = next(iter(structured_timestamps))
                                    if now - structured_timestamps[oldest] <= 30:
                                        break
                                    del structured_timestamps[oldest]
                                structured_timestamps.pop(timestamp, None)
                                structured_timestamps[timestamp] = now
                            logger.debug(f"[Subtitle JSON] Emit segment={data.get('segment_id')}")
                            self._broadcast({"type": "subtitle", "data": data})
                            continue

                        safe_clean_line = _redact_engine_output(clean_line, command_secrets)
                        if clean_line.startswith(('[INFO]', '[WARNING]', '[ERROR]', '[DEBUG]')):
                            stdout_traceback = 0
                        elif stdout_traceback or clean_line.startswith((
                            "Traceback (most recent call last):",
                            "During handling of the above exception",
                            "The above exception was the direct cause",
                        )):
                            stdout_traceback += 1
                            _log_engine_output("error", clean_line, command_secrets, "[STDOUT] ")
                            if (stdout_traceback >= 200 or not (
                                clean_line[:1].isspace()
                                or clean_line.startswith(("Traceback (most recent call last):",
                                                          "During handling of the above exception",
                                                          "The above exception was the direct cause"))
                            )):
                                stdout_traceback = 0
                            continue
                        clean_line = clean_line.strip()

                        # Older workers sent these diagnostics to stdout. They are
                        # never subtitle content, even without a log-level prefix.
                        if clean_line.startswith(('[FAMILY OPTIMIZER]', '[HY-MT2 OPTIMIZER]',
                                                  'Translation failed:', 'Translation timeout:')):
                            logger.debug("%s", safe_clean_line)
                            continue

                        if _ASR_READY_EVENT in clean_line or "Initialization complete, starting up" in clean_line:
                            self.asr_ready = True
                            self._broadcast({"type": "status", "data": {"asr_ready": True}})
                            if _ASR_READY_EVENT in clean_line:
                                continue

                        clean_line, latency_metrics = _extract_latency_metrics(clean_line)
                        
                        diagnostic = _diagnostic_status(safe_clean_line, diagnostic_messages, time.monotonic(), cmd)
                        if diagnostic is not None:
                            getattr(logger, diagnostic["data"]["level"])("%s", diagnostic["data"]["message"])
                            self._broadcast(diagnostic)

                        # 處理並過濾日誌行
                        if any(marker in clean_line for marker in ['[INFO]', '[ERROR]', '[WARNING]', '[DEBUG]']):
                            if clean_line.startswith('[DEBUG]'):
                                _log_engine_output("debug", clean_line, command_secrets, "[STDOUT] ")
                            if '[INFO]' in clean_line:
                                msg = safe_clean_line.replace('[INFO]', '').strip()
                                # 篩選出載入與就緒相關的重要狀態日誌，並廣播給前端
                                if any(kw in msg for kw in ['Loading', 'loaded', 'Initialization', 'quantization', 'Attention', 'device', 'VAD', 'detected', 'complete', 'context enabled', 'Parakeet', 'memory']):
                                    # 簡單的英文日誌中文化映射，提升使用者體驗
                                    zh_msg = msg
                                    if 'Loading Qwen3-ASR model' in msg:
                                        zh_msg = "正在載入 Qwen3-ASR 語音辨識模型 (預估 10~30 秒)..."
                                    elif 'Loading Whisper model' in msg:
                                        model_name = msg.split(':')[-1].strip() if ':' in msg else ''
                                        zh_msg = f"正在載入 Whisper 語音辨識模型 ({model_name})..."
                                    elif 'Initialization complete' in msg:
                                        zh_msg = "語音辨識系統初始化完成，開始接收音訊 🎙️"
                                    elif 'FlashAttention-2 detected' in msg:
                                        zh_msg = "偵測到 FlashAttention-2，已啟用 GPU 硬體加速推論"
                                    elif 'Using PyTorch SDPA' in msg:
                                        zh_msg = "已啟用 PyTorch SDPA 加速推論"
                                    elif 'Enabling 4-bit quantization' in msg:
                                        zh_msg = "已啟用 4-bit 量化 (NF4) 以節省顯存使用"
                                    elif 'Qwen3-ASR context enabled' in msg:
                                        zh_msg = "已載入術語對照表 (ASR Context)"
                                    
                                    self._broadcast({
                                        "type": "status",
                                        "data": {"message": zh_msg}
                                    })
                            continue

                        # 將實際輸出寫入後端終端,方便確認有無輸出
                        _log_engine_output("debug", clean_line, command_secrets, "[STDOUT] ")
                        
                        # 檢查是否包含時間戳
                        timestamp_match = re.search(
                            r'(\d{1,2}:\d{2}:\d{2},\d+)\s*-->\s*(\d{1,2}:\d{2}:\d{2},\d+)', 
                            clean_line
                        )
                        
                        if timestamp_match:
                            timestamp = f"{timestamp_match.group(1)} -> {timestamp_match.group(2)}"
                            remaining_text = clean_line[timestamp_match.end():].strip()

                            if timestamp in structured_timestamps:
                                continue
                            
                            # 初始化該時間戳的字典
                            if timestamp not in pending_subtitles:
                                pending_subtitles[timestamp] = {
                                    "original": "",
                                    "translated": "",
                                    "created_at": time.time()
                                }
                            
                            if is_translation or hide_transcribe_result:
                                pending_subtitles[timestamp]["translated"] = remaining_text
                            else:
                                pending_subtitles[timestamp]["original"] = remaining_text
                            pending_subtitles[timestamp].update(latency_metrics)
                            
                            # 即時發送給前端 (包含原文與翻譯現況)
                            data = {
                                "timestamp": timestamp,
                                "original": pending_subtitles[timestamp]["original"],
                                "translated": pending_subtitles[timestamp]["translated"],
                                "asr_latency_ms": pending_subtitles[timestamp].get("asr_latency_ms"),
                                "llm_latency_ms": pending_subtitles[timestamp].get("llm_latency_ms"),
                                "translation_retry_ms": pending_subtitles[timestamp].get("translation_retry_ms"),
                                "translation_queue_latency_ms": pending_subtitles[timestamp].get(
                                    "translation_queue_latency_ms"
                                ),
                                "total_latency_ms": pending_subtitles[timestamp].get("total_latency_ms"),
                            }
                            logger.debug(f"[Subtitle] Emit: {_redact_engine_output(str(data), command_secrets)}")
                            self._broadcast({"type": "subtitle", "data": data})
                        else:
                            # 沒有時間戳的行（罕見，fallback 處理）
                            if clean_line:
                                logger.debug(f"[Buffer] 純文本(無時間戳): '{safe_clean_line}'")
                                data = {
                                    "timestamp": "",
                                    "original": "" if hide_transcribe_result else clean_line,
                                    "translated": clean_line if hide_transcribe_result else ""
                                }
                                self._broadcast({"type": "subtitle", "data": data})
                        
                        # 清理超過 30 秒的舊緩存，避免記憶體洩漏
                        current_time = time.time()
                        for ts in list(pending_subtitles.keys()):
                            if current_time - pending_subtitles[ts]["created_at"] > 30:
                                del pending_subtitles[ts]
                        for ts in list(structured_timestamps.keys()):
                            if current_time - structured_timestamps[ts] > 30:
                                del structured_timestamps[ts]
                                
                except Exception as e:
                    logger.error(f"Read thread error: {e}")
            
            # 啟動讀取線程
            read_thread = threading.Thread(target=read_output, daemon=True)
            read_thread.start()
            
            # 等待進程結束（在背景）
            self._wait_thread = threading.Thread(
                target=self._wait_process, args=(read_thread, stderr_thread), daemon=True)
            self._wait_thread.start()
            
        except Exception as e:
            import traceback
            logger.error(f"Process error: {type(e).__name__}: {e}")
            logger.error(f"Full traceback:\n{traceback.format_exc()}")
            self._broadcast({
                "type": "error",
                "data": {"message": f"{type(e).__name__}: {e}"}
            })
            self._broadcast({"type": "status", "data": {"status": "error", "code": -1}})
            self.asr_ready = False

    async def _process_subtitle_buffer(self, buffer: List[dict]):
        """處理字幕緩存
        
        buffer 格式:
        [
            {'timestamp': '00:00:01,200 -> 00:00:03,500', 'text': '可選的同行文本'},
            {'text': '原文或翻譯'},
            {'text': '翻譯(如果有兩行)'}
        ]
        """
        if not buffer:
            return
        
        logger.debug(f"[Buffer] Processing: {buffer}")
        
        # 提取時間戳
        timestamp = None
        texts = []
        
        for item in buffer:
            if 'timestamp' in item:
                timestamp = item['timestamp']
                if item.get('text'):  # 時間戳同行可能有文本
                    texts.append(item['text'])
            elif item.get('text'):
                texts.append(item['text'])
        
        if not texts:
            return
        
        # 判斷是原文+翻譯 還是 只有翻譯
        data = {"timestamp": timestamp or ""}
        
        hide_transcribe_result = self.config.get('output_notification', {}).get('hide_transcribe_result', False)
        
        logger.debug(f"[Buffer] texts={texts}, timestamp={timestamp}, hide_transcribe={hide_transcribe_result}")
        
        # 簡化邏輯:根據文本行數判斷
        if len(texts) >= 2:
            # 有兩行文本:第一行=原文,第二行=翻譯
            data["original"] = texts[0]
            data["translated"] = texts[1]
            logger.debug(f"[Buffer] Case: 2 texts -> first=original, second=translated")
        elif len(texts) == 1:
            # 只有一行文本
            text = texts[0]
            
            if hide_transcribe_result:
                # 如果隱藏轉錄,所有輸出都是翻譯
                data["original"] = ""
                data["translated"] = text
                logger.debug(f"[Buffer] Case: hide_transcribe=True -> translated only")
            else:
                # 正常模式:單行文本視為原文(可能還在等待翻譯)
                data["original"] = text
                data["translated"] = ""
                logger.debug(f"[Buffer] Case: single text -> original (waiting for translation)")
        
        logger.debug(f"[Subtitle] Emit: {data}")
        self._broadcast({"type": "subtitle", "data": data})



    async def stream_output(self, since=None) -> AsyncGenerator[Dict, None]:
        """SSE 事件生成器（每個連線訂閱專屬 Queue，避免多客戶端等連互憑事件）"""
        logger.info(f"[Task {self.task_id}] Stream output started")
        my_queue = self._subscribe(since)
        try:
            yield {"type": "status", "data": {"asr_ready": self.running and self.asr_ready}}
            while True:
                try:
                    event = await asyncio.wait_for(my_queue.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    # A terminal may still be queued on the loop behind subtitles.
                    with self._subscriber_lock:
                        if not self.running and not self._terminal and my_queue.empty():
                            break
                    yield {"type": "ping", "data": {}}
                    continue
                yield event
                # The terminal status itself is the FIFO end sentinel.
                if event["type"] == "status" and event["data"].get("status") in ("completed", "error"):
                    break
        finally:
            self._unsubscribe(my_queue)
    
    def _wait_process(self, read_thread, stderr_thread):
        while (return_code := self.process.poll()) is None:
            time.sleep(0.5)
        if self.process_job is not None:
            self.process_job.close()
        logger.info("Process exited with code: %s", return_code)
        deadline = time.monotonic() + 10.0
        for reader in (read_thread, stderr_thread):
            reader.join(timeout=max(0.0, deadline - time.monotonic()))
        if read_thread.is_alive() or stderr_thread.is_alive():
            logger.warning("Timed out draining translation output for %s", self.task_id)
        intentional_stop = self.stop_requested
        if return_code != 0 and not intentional_stop:
            logger.error(
                "Translation subprocess exited with code %s. "
                "See logs/translator_stderr.log for stderr output.",
                return_code,
            )
            if self.config.get('url') == 'process_audio':
                self._broadcast({
                    'type': 'error',
                    'data': {'message': '指定程式收音已停止；程式可能已關閉或擷取失敗，請重新選擇並測試來源。'}
                })
        elif return_code != 0:
            logger.info(
                "Translation subprocess exited with code %s after an intentional stop",
                return_code,
            )
        status = "completed" if return_code == 0 or intentional_stop else "error"
        self._broadcast({
            "type": "status",
            "data": {"status": status, "code": return_code}
        })

    async def stop(self):
        """要求子進程排空字幕，逾時強制停止"""
        self._stop_requested = True
        self.asr_ready = False
        
        startup = self._startup_task
        if startup is not None and not startup.done():
            startup.cancel()
            await asyncio.gather(startup, return_exceptions=True)

        if self.process is not None:
            # A slow OS kill or blocked reader must not hold the HTTP request open.
            try:
                await asyncio.wait_for(asyncio.shield(asyncio.to_thread(self._stop_and_join)), timeout=4.9)
            except asyncio.TimeoutError:
                logger.warning("Timed out waiting for task %s to finish", self.task_id)
            except Exception:
                logger.exception("Task cleanup failed")
        if not self._terminal:
            self._broadcast({"type": "status", "data": {"status": "completed", "code": 0}})
        logger.info(f"Task {self.task_id} stopped")

    def _stop_and_join(self):
        deadline = time.monotonic() + 4.8
        self._stop_processes()
        if self._wait_thread is not None:
            self._wait_thread.join(timeout=max(0, deadline - time.monotonic()))

    def _stop_processes(self):
        process = self.process
        if process and process.poll() is None and getattr(process, "stdin", None):
            try:
                process.stdin.close()  # EOF requests capture stop and exporter drain.
                process.wait(timeout=3.0)
                if self.process_job:
                    self.process_job.close()
                return
            except subprocess.TimeoutExpired:
                logger.warning("Subtitle drain timed out, terminating process tree")
            except (OSError, ValueError):
                logger.warning("Could not request subtitle drain", exc_info=True)
        if self.process and (self.process_job is not None or self.process.poll() is None):
            pid = self.process.pid
            logger.info(f"Terminating translation subprocess (PID: {pid})")
            try:
                if os.name == 'nt':
                    kill_process_tree(self.process, timeout=5, job=self.process_job)
                    logger.info(f"Process tree {pid} terminated")
                    return
                self.process.kill()
                self.process.wait(timeout=1.0)
            except Exception as e:
                logger.error(f"Failed to terminate process {pid}: {e}")
        

# 全域管理器 (簡單字典實作)
active_translations: Dict[str, TranslationContext] = {}

# 相容舊版測試，子進程不再重用
persistent_process = None


def get_task(task_id: str) -> Optional[TranslationContext]:
    return active_translations.get(task_id)

def create_task(config: Dict[str, Any]) -> str:
    task_id = str(uuid.uuid4())
    context = TranslationContext(config, task_id)
    active_translations[task_id] = context
    return task_id

def remove_task(task_id: str):
    if task_id in active_translations:
        del active_translations[task_id]
