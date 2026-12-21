import os
import sys
import queue
import time
import threading
from urllib.parse import urlencode, urlparse, urlunparse

import requests

from .common import TranslationTask, LoopWorkerBase, sec2str, start_daemon_thread, BOLD, ENDC, WARNING
from .common import SUBTITLE_EVENT_PREFIX as SUBTITLE_EVENT_PREFIX, emit_subtitle_event
from .subtitle_sharing import format_srt_timestamp
from .latency_stats import LatencyWindow

DISCORD_MAX_RATE_LIMIT_RETRIES = 5


def normalize_subtitle_share_push_url(url: str | None) -> str | None:
    if not url:
        return url
    parsed = urlparse(url)
    if parsed.hostname not in {"0.0.0.0", "::"}:
        return url
    netloc = "127.0.0.1"
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    return urlunparse(parsed._replace(netloc=netloc))


def _format_latency_ms(value: float | None) -> float | None:
    if value is None:
        return None
    return round(value, 1)


def _format_latency_log(task: TranslationTask) -> str:
    parts = []
    trace_metrics = task.latency_trace.metrics()
    if trace_metrics.get("speech_to_slice_ms") is not None:
        parts.append(f"Slice {trace_metrics['speech_to_slice_ms']:.0f}ms")
    if task.asr_latency_ms is not None:
        parts.append(f"ASR {task.asr_latency_ms:.0f}ms")
    if trace_metrics.get("asr_queue_ms") is not None:
        parts.append(f"ASR Queue {trace_metrics['asr_queue_ms']:.0f}ms")
    if trace_metrics.get("assembler_wait_ms") is not None:
        parts.append(f"Assembler {trace_metrics['assembler_wait_ms']:.0f}ms")
    if task.llm_latency_ms is not None:
        parts.append(f"LLM {task.llm_latency_ms:.0f}ms")
    if task.translation_queue_latency_ms is not None:
        parts.append(f"Queue {task.translation_queue_latency_ms:.0f}ms")
    if task.translation_retry_ms is not None:
        parts.append(f"Retry {task.translation_retry_ms:.0f}ms")
    if task.total_latency_ms is not None:
        parts.append(f"Total {task.total_latency_ms:.0f}ms")
    if trace_metrics.get("end_to_end_ms") is not None:
        parts.append(f"E2E {trace_metrics['end_to_end_ms']:.0f}ms")
    if not parts:
        return ""
    return f" [Latency: {' | '.join(parts)}]"


def _parse_nonnegative_float(value) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, parsed)


def _discord_retry_after(response) -> float | None:
    delays = [
        _parse_nonnegative_float(response.headers.get("Retry-After")),
        _parse_nonnegative_float(response.headers.get("X-RateLimit-Reset-After")),
    ]
    try:
        payload = response.json()
    except (ValueError, requests.exceptions.JSONDecodeError):
        payload = None
    if isinstance(payload, dict):
        delays.append(_parse_nonnegative_float(payload.get("retry_after")))
    valid_delays = [delay for delay in delays if delay is not None]
    return max(valid_delays) if valid_delays else None


def _discord_bucket_delay(response) -> float | None:
    if response.headers.get("X-RateLimit-Remaining") != "0":
        return None
    return _discord_retry_after(response)


class ResultExporter(LoopWorkerBase):

    def __init__(self, cqhttp_url: str, cqhttp_token: str, discord_webhook_url: str, telegram_token: str,
                 telegram_chat_id: int, output_file_path: str, proxy: str, output_whisper_result: bool,
                 output_timestamps: bool, subtitle_share_push_url: str | None = None,
                 subtitle_share_token: str | None = None, show_latency_log: bool = False,
                 gui_callback=None, require_translation: bool = False,
                 emit_json_events: bool = False) -> None:
        self.proxies = {"http": proxy, "https": proxy} if proxy else None
        self.cqhttp_queue = None
        self.discord_queue = None
        self.telegram_queue = None
        self.file_queue = None
        self._file_thread = None
        self._file_stop_event = threading.Event()
        self.subtitle_share_queue = None
        self.subtitle_share_push_url = normalize_subtitle_share_push_url(subtitle_share_push_url)
        self.subtitle_share_token = subtitle_share_token
        self.output_whisper_result = output_whisper_result
        self.output_timestamps = output_timestamps
        self.output_file_path = output_file_path  # 保留以判斷是否為 SRT
        self.show_latency_log = show_latency_log
        self.gui_callback = gui_callback  # GUI 回呼函式
        self.require_translation = require_translation
        self.emit_json_events = emit_json_events
        self.on_segment_finalized = None
        self.latency_window = LatencyWindow(maxlen=50)

        if subtitle_share_push_url and self.subtitle_share_push_url != subtitle_share_push_url:
            print(f"{WARNING}Replaced subtitle share push host with 127.0.0.1: {self.subtitle_share_push_url}")

        if cqhttp_url:
            self.cqhttp_queue = queue.SimpleQueue()
            start_daemon_thread(self._send_message_to_cqhttp, url=cqhttp_url, token=cqhttp_token)
        if discord_webhook_url:
            self.discord_queue = queue.SimpleQueue()
            start_daemon_thread(self._send_message_to_discord, webhook_url=discord_webhook_url)
        if telegram_token and telegram_chat_id:
            self.telegram_queue = queue.SimpleQueue()
            start_daemon_thread(self._send_message_to_telegram, token=telegram_token, chat_id=telegram_chat_id)
        if output_file_path:
            self.file_queue = queue.SimpleQueue()
            self._file_counter = 0
            self._file_thread = start_daemon_thread(self._write_message_to_file, file_path=output_file_path)
        if subtitle_share_push_url and subtitle_share_token:
            self.subtitle_share_queue = queue.SimpleQueue()
            start_daemon_thread(self._send_event_to_subtitle_share)

    def _send_message_to_cqhttp(self, url: str, token: str):
        headers = {'Authorization': f'Bearer {token}'} if token else None
        while True:
            text = self.cqhttp_queue.get()
            if text is None:
                break
            data = {'message': text}
            try:
                requests.post(url, headers=headers, data=data, timeout=10, proxies=self.proxies)
            except Exception as e:
                print(f'[WARNING] cqhttp 推送失敗: {e}', file=sys.stderr, flush=True)

    def _send_message_to_discord(self, webhook_url: str):
        while True:
            text = self.discord_queue.get()
            if text is None:
                break
            try:
                chunks = []
                for line in text.split('\n'):
                    if not line:
                        continue
                    while len(line) > 1900:
                        chunks.append(line[:1900])
                        line = line[1900:]
                    chunks.append(line)
                if not chunks:
                    chunks = ['\u200b']
                for sub_text in chunks:
                    self._post_discord_chunk(webhook_url, sub_text)
            except Exception as e:
                print(f"[WARNING] Discord webhook error: {e}", file=sys.stderr, flush=True)

    def _post_discord_chunk(self, webhook_url: str, text: str) -> bool:
        data = {'content': text}
        for attempt in range(DISCORD_MAX_RATE_LIMIT_RETRIES + 1):
            response = requests.post(webhook_url, json=data, timeout=10, proxies=self.proxies)
            if response.status_code == 429:
                retry_after = _discord_retry_after(response)
                if retry_after is None or attempt >= DISCORD_MAX_RATE_LIMIT_RETRIES:
                    print(f"[WARNING] Discord webhook failed: {response.status_code} {response.text}", file=sys.stderr, flush=True)
                    return False
                time.sleep(retry_after)
                continue
            if response.status_code >= 300:
                print(f"[WARNING] Discord webhook failed: {response.status_code} {response.text}", file=sys.stderr, flush=True)
                return False
            bucket_delay = _discord_bucket_delay(response)
            if bucket_delay:
                time.sleep(bucket_delay)
            return True
        return False

    def _send_message_to_telegram(self, token: str, chat_id: int):
        while True:
            text = self.telegram_queue.get()
            if text is None:
                break
            url = f'https://api.telegram.org/bot{token}/sendMessage'
            params = urlencode({'chat_id': chat_id, 'text': text})
            try:
                requests.post(f'{url}?{params}', timeout=10, proxies=self.proxies)
            except Exception as e:
                print(f'[WARNING] Telegram 推送失敗: {e}', file=sys.stderr, flush=True)

    def _write_message_to_file(self, file_path: str):
        is_srt = file_path.lower().endswith('.srt')
        stop_retries = 0

        def retry():
            nonlocal stop_retries
            if self._file_stop_event.is_set():
                if stop_retries >= 10:
                    print(f'{WARNING}字幕檔案仍無法寫入，停止重試；尚未儲存的字幕將遺失。', flush=True)
                    return False
                stop_retries += 1
            time.sleep(1)
            return True

        parent = os.path.dirname(os.path.abspath(file_path))
        # Initialize once per task; a retry must never truncate saved subtitles.
        parent_ready = False
        while True:
            try:
                if not parent_ready:
                    os.makedirs(parent, exist_ok=True)
                    parent_ready = True
                with open(file_path, 'wb'):
                    pass
                break
            except OSError as exc:
                print(f'{WARNING}字幕檔案無法開啟，1 秒後重試： {exc}', flush=True)
                if not retry():
                    return
        while True:
            text = self.file_queue.get()
            if text is None:
                break
            counter = self._file_counter + 1 if is_srt else 0
            payload = (f'{counter}\n{text}\n\n' if is_srt else text + '\n\n').encode('utf-8')
            offset = None
            # Keep the current cue until it is committed, preserving order and
            # numbering even if Windows temporarily denies access to the file.
            while True:
                try:
                    try:
                        handle = open(file_path, 'r+b')
                    except FileNotFoundError:
                        # Append mode cannot truncate a file recreated by another writer.
                        offset = None
                        with open(file_path, 'ab'):
                            pass
                        handle = open(file_path, 'r+b')
                    with handle as f:
                        if offset is None:
                            f.seek(0, os.SEEK_END)
                            offset = f.tell()
                        else:
                            f.seek(offset)
                            f.truncate()
                        try:
                            f.write(payload)
                            f.flush()
                        except OSError:
                            f.seek(offset)
                            f.truncate()
                            raise
                    if is_srt:
                        self._file_counter = counter
                    break
                except OSError as exc:
                    print(f'{WARNING}Subtitle file write failed; retaining cue and retrying in 1s: {exc}', flush=True)
                    if not retry():
                        return

    def _send_event_to_subtitle_share(self):
        headers = {'Authorization': f'Bearer {self.subtitle_share_token}'}
        while True:
            event = self.subtitle_share_queue.get()
            if event is None:
                break
            try:
                requests.post(self.subtitle_share_push_url,
                              headers=headers,
                              json=event,
                              timeout=3,
                              proxies=self.proxies)
            except Exception as e:
                print(f'[WARNING] 字幕推送失敗: {e}', file=sys.stderr, flush=True)

    def loop(self, input_queue: queue.SimpleQueue[TranslationTask]):
        while True:
            task = input_queue.get()
            if task is None:
                if self.cqhttp_queue:
                    self.cqhttp_queue.put(None)
                if self.discord_queue:
                    self.discord_queue.put(None)
                if self.telegram_queue:
                    self.telegram_queue.put(None)
                if self.file_queue:
                    self._file_stop_event.set()
                    self.file_queue.put(None)
                    if self._file_thread is not None:
                        self._file_thread.join()
                if self.subtitle_share_queue:
                    self.subtitle_share_queue.put({"event": "status", "data": {"status": "completed", "code": 0}})
                    self.subtitle_share_queue.put(None)
                break

            from .qwen3_asr_postprocess import strip_unknown_token
            task.transcript = strip_unknown_token(task.transcript)
            task.translation = strip_unknown_token(task.translation)
            subtitle_timestamp = (
                f'{format_srt_timestamp(task.time_range[0])} -> {format_srt_timestamp(task.time_range[1])}'
            )
            delivered_at = time.perf_counter()
            task.latency_trace.subtitle_delivered_at = delivered_at
            if task.total_latency_ms is None:
                task.total_latency_ms = (delivered_at - task.created_at_monotonic) * 1000
            latency_trace = task.latency_trace.metrics()
            self.latency_window.add(latency_trace)
            subtitle_event_data = {
                "state": "final",
                "timestamp": subtitle_timestamp,
                "original": task.transcript or "",
                "translated": task.translation or "",
                "asr_latency_ms": _format_latency_ms(task.asr_latency_ms),
                "llm_latency_ms": _format_latency_ms(task.llm_latency_ms),
                "translation_retry_ms": _format_latency_ms(task.translation_retry_ms),
                "translation_retry_count": task.translation_retry_count,
                "translation_queue_latency_ms": _format_latency_ms(task.translation_queue_latency_ms),
                "total_latency_ms": _format_latency_ms(task.total_latency_ms),
                "segment_id": task.segment_id,
                "translation_provider": task.translation_provider,
                "translation_model": task.translation_model,
                **latency_trace,
                "latency_trace": latency_trace,
                "latency_window": self.latency_window.snapshot(),
            }
            if not task.translation:
                if task.translation_error:
                    subtitle_event_data["translation_error"] = task.translation_error
                if getattr(task, "_translation_expired", False):
                    subtitle_event_data["translation_status"] = "timeout"
                elif task.translation_failed:
                    subtitle_event_data["translation_status"] = "failed"
            if self.on_segment_finalized is not None and task.segment_id is not None:
                try:
                    self.on_segment_finalized(task.segment_id)
                except Exception:
                    pass
            if self.emit_json_events:
                emit_subtitle_event(subtitle_event_data)

            # GUI 回呼
            if self.gui_callback:
                try:
                    self.gui_callback(task)
                except Exception as e:
                    print(f"[WARNING] GUI callback error: {e}", file=sys.stderr, flush=True)

            timestamp_text = f'{sec2str(task.time_range[0])} --> {sec2str(task.time_range[1])}'
            text_to_send = (task.transcript + '\n') if self.output_whisper_result else ''
            if self.output_timestamps:
                text_to_send = timestamp_text + '\n' + text_to_send

            latency_log = _format_latency_log(task) if self.show_latency_log else ""

            if task.translation:
                # Legacy stdout is line framed; preserve full text in JSON/files
                # while preventing continuation lines from becoming new subtitles.
                text_to_print = ' '.join(task.translation.splitlines())
                if self.output_timestamps:
                    text_to_print = timestamp_text + ' ' + text_to_print
                text_to_print += latency_log
                text_to_print = text_to_print.strip()
                # JSON is the authoritative subtitle on the subprocess pipe.
                # A second human-readable copy can be parsed as another subtitle
                # (rounded timestamps, disabled timestamps, or multiline text).
                if not self.emit_json_events:
                    print(f'{BOLD}{text_to_print}{ENDC}', flush=True)
                text_to_send += task.translation
            elif latency_log and not self.emit_json_events:
                text_to_print = latency_log.strip()
                if self.output_timestamps:
                    text_to_print = timestamp_text + ' ' + text_to_print
                print(text_to_print, flush=True)
            elif task.transcript and not self.emit_json_events:
                # 如果有轉錄但沒有翻譯，輸出警告或除錯訊息
                text_to_print = task.transcript
                if self.output_timestamps:
                    text_to_print = timestamp_text + ' ' + text_to_print
                print(text_to_print, flush=True)

            text_to_send = text_to_send.strip()
            if self.cqhttp_queue:
                self.cqhttp_queue.put(text_to_send)
            if self.discord_queue:
                self.discord_queue.put(text_to_send)
            if self.telegram_queue:
                self.telegram_queue.put(text_to_send)
            if self.file_queue:
                # SRT 格式強制包含時間戳（不受 output_timestamps 旗標影響）
                is_srt = self.output_file_path and self.output_file_path.lower().endswith('.srt')
                if is_srt and not self.output_timestamps:
                    text_to_file = timestamp_text + '\n'
                    text_to_file += (task.transcript + '\n') if self.output_whisper_result else ''
                    if task.translation:
                        text_to_file += task.translation
                    if self.require_translation and not task.translation:
                        text_to_file = text_to_file.rstrip() + '\n'
                    else:
                        text_to_file = text_to_file.strip()
                else:
                    text_to_file = text_to_send
                self.file_queue.put(text_to_file)

            if self.subtitle_share_queue:
                self.subtitle_share_queue.put({
                    "event": "subtitle",
                    "data": subtitle_event_data,
                })
