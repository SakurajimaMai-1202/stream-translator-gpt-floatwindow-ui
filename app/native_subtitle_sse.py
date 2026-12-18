"""Qt-native SSE subscriber for the floating subtitle window."""

from __future__ import annotations

import json
import logging
from typing import Any

from PyQt6.QtCore import QElapsedTimer, QObject, QTimer, QUrl, pyqtSignal
from PyQt6.QtCore import Qt
from PyQt6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from sse_parser import SseEventParser

# Must match backend.core.admin_auth.TOKEN_HEADER; remote clients never import backend.
TOKEN_HEADER = "X-FloatWindow-Token"


logger = logging.getLogger(__name__)

STREAM_IDLE_MS = 12_000
STREAM_HEALTHY_MS = 3_000
STATUS_TRANSFER_TIMEOUT_MS = 10_000


class NativeSubtitleSseClient(QObject):
    """Subscribe the native subtitle renderer directly to the backend SSE."""

    subtitleReceived = pyqtSignal(str)
    taskStarted = pyqtSignal(str)
    asrReadyChanged = pyqtSignal(bool)
    connectionStateChanged = pyqtSignal(str)

    def __init__(self, base_url: str, parent: QObject | None = None, *, token: str | None = None) -> None:
        super().__init__(parent)
        self.base_url = base_url.rstrip("/")
        self._token_header = TOKEN_HEADER
        if token is None:
            from backend.core.admin_auth import TOKEN_HEADER as admin_token_header, get_admin_token
            self._token_header = admin_token_header
            token = get_admin_token()
        self._token = token
        self._manager = QNetworkAccessManager(self)
        self._poll_timer = QTimer(self)
        self._poll_timer.setSingleShot(True)
        self._poll_timer.timeout.connect(self._request_active_task)
        self._readiness_timer = QTimer(self)
        self._readiness_timer.setInterval(2000)
        self._idle_timer = QTimer(self)
        self._idle_timer.setSingleShot(True)
        self._idle_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._idle_timer.setInterval(STREAM_IDLE_MS)
        self._idle_timer.timeout.connect(self._stream_timed_out)
        self._stream_activity = QElapsedTimer()
        self._has_sse_readiness = False
        self._readiness_timer.timeout.connect(self._request_readiness)
        self._running = False
        self._request_in_flight = False
        self._active_reply: QNetworkReply | None = None
        self._readiness_reply: QNetworkReply | None = None
        self._stream_reply: QNetworkReply | None = None
        self._parser: SseEventParser | None = None
        self._reconnect_attempt = 0
        self._resume_task = None
        self._last_event_id = None
        self._current_task_id: str | None = None

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._reconnect_attempt = 0
        self._readiness_timer.start()
        self._schedule_poll(0)

    def stop(self) -> None:
        self._running = False
        self._poll_timer.stop()
        self._readiness_timer.stop()
        self._idle_timer.stop()
        self._request_in_flight = False
        for reply in (self._active_reply, self._stream_reply, self._readiness_reply):
            if reply is not None and reply.isRunning():
                reply.abort()
        self._active_reply = None
        self._readiness_reply = None
        self._stream_reply = None
        self._parser = None
        self._current_task_id = None
        self.asrReadyChanged.emit(False)
        self.connectionStateChanged.emit("stopped")

    def _schedule_poll(self, delay_ms: int) -> None:
        if self._running:
            self._poll_timer.start(max(0, delay_ms))

    def _request(self, path: str, *, transfer_timeout_ms: int = 0) -> QNetworkRequest:
        request = QNetworkRequest(QUrl(f"{self.base_url}{path}"))
        request.setRawHeader(b"Accept", b"application/json, text/event-stream")
        request.setRawHeader(b"Cache-Control", b"no-cache")
        if self._token:
            request.setRawHeader(self._token_header.encode("ascii"), self._token.encode("utf-8"))
        if transfer_timeout_ms:
            request.setTransferTimeout(transfer_timeout_ms)
        return request

    def _request_active_task(self) -> None:
        if not self._running or self._request_in_flight or self._stream_reply is not None:
            return
        self._request_in_flight = True
        self.connectionStateChanged.emit("discovering")
        reply = self._manager.get(self._request(
            "/api/translation/active-task", transfer_timeout_ms=STATUS_TRANSFER_TIMEOUT_MS,
        ))
        self._active_reply = reply
        reply.finished.connect(lambda current=reply: self._active_task_finished(current))

    def _active_task_finished(self, reply: QNetworkReply) -> None:
        if reply is not self._active_reply:
            reply.deleteLater()
            return
        self._active_reply = None
        self._request_in_flight = False
        payload = bytes(reply.readAll())
        error = reply.error()
        reply.deleteLater()
        if not self._running:
            return
        if error != QNetworkReply.NetworkError.NoError:
            logger.warning("原生字幕查詢 active task 失敗: %s", error.name)
            self._schedule_reconnect()
            return

        try:
            data: dict[str, Any] = json.loads(payload.decode("utf-8"))
            if not isinstance(data, dict):
                raise TypeError("Expected an active-task object")
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
            logger.warning("原生字幕收到無效的 active task 回應")
            self._schedule_reconnect()
            return

        task_id = data.get("task_id") if data.get("success") else None
        if not task_id:
            self._current_task_id = None
            self.asrReadyChanged.emit(False)
            self.connectionStateChanged.emit("waiting")
            self._reconnect_attempt = 0
            self._schedule_poll(3000)
            return
        self._open_stream(str(task_id))

    def _request_readiness(self) -> None:
        task_id = self._current_task_id
        if not self._running or not task_id or self._has_sse_readiness or self._readiness_reply is not None:
            return
        reply = self._manager.get(self._request(
            f"/api/translation/status/{task_id}", transfer_timeout_ms=STATUS_TRANSFER_TIMEOUT_MS,
        ))
        self._readiness_reply = reply
        reply.finished.connect(lambda current=reply, expected=task_id: self._readiness_finished(current, expected))

    def _readiness_finished(self, reply: QNetworkReply, task_id: str) -> None:
        if reply is not self._readiness_reply:
            reply.deleteLater()
            return
        self._readiness_reply = None
        payload = bytes(reply.readAll())
        error = reply.error()
        reply.deleteLater()
        if (
            not self._running or self._has_sse_readiness
            or task_id != self._current_task_id or error != QNetworkReply.NetworkError.NoError
        ):
            return
        try:
            status = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
            return
        if isinstance(status, dict) and status.get("success"):
            self.asrReadyChanged.emit(bool(status.get("is_running") and status.get("asr_ready")))

    def _open_stream(self, task_id: str) -> None:
        if not self._running or self._stream_reply is not None:
            return
        self.connectionStateChanged.emit("connecting")
        if self._current_task_id != task_id:
            self._current_task_id = task_id
            self.asrReadyChanged.emit(False)
            self.taskStarted.emit(task_id)
        self._has_sse_readiness = False
        self._readiness_timer.start()
        self._stream_activity.invalidate()
        self._parser = SseEventParser()
        if self._resume_task != task_id:
            self._resume_task = task_id
            self._last_event_id = None
        request = self._request(f"/api/translation/stream/{task_id}")
        if self._last_event_id:
            request.setRawHeader(b"Last-Event-ID", self._last_event_id.encode("utf-8"))
        reply = self._manager.get(request)
        self._stream_reply = reply
        self._idle_timer.start()
        reply.readyRead.connect(lambda current=reply: self._stream_ready_read(current))
        reply.finished.connect(lambda current=reply: self._stream_finished(current))
        logger.info("原生字幕直接訂閱 SSE task=%s", task_id)

    def _stream_timed_out(self) -> None:
        if self._running and self._stream_reply is not None:
            logger.warning("字幕 SSE 閒置 %s 毫秒，關閉連線", STREAM_IDLE_MS)
            self._stream_reply.abort()

    def _stream_ready_read(self, reply: QNetworkReply) -> None:
        if reply is not self._stream_reply or self._parser is None:
            return
        chunk = bytes(reply.readAll())
        if not chunk:
            return
        self._idle_timer.start()
        if not self._stream_activity.isValid():
            self._stream_activity.start()
            self.connectionStateChanged.emit("connected")
        events = self._parser.feed(chunk)
        if self._parser.last_event_id is not None:
            self._last_event_id = self._parser.last_event_id
        for event_type, payload in events:
            if event_type == "subtitle":
                try:
                    subtitle = json.loads(payload)
                except json.JSONDecodeError:
                    subtitle = None
                if not isinstance(subtitle, dict):
                    logger.warning("原生字幕 SSE 收到無效 JSON")
                    continue
                self.subtitleReceived.emit(payload)
            elif event_type == "status":
                try:
                    status = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                if not isinstance(status, dict):
                    continue
                terminal = status.get("status") in ("completed", "error", "stopped")
                if terminal or "asr_ready" in status:
                    self._has_sse_readiness = True
                    self._readiness_timer.stop()
                    self.asrReadyChanged.emit(not terminal and bool(status.get("asr_ready")))
            elif event_type in ("error", "completed"):
                self.asrReadyChanged.emit(False)
                reply.abort()
                return

    def _stream_finished(self, reply: QNetworkReply) -> None:
        if reply is not self._stream_reply:
            reply.deleteLater()
            return
        self._idle_timer.stop()
        error = reply.error()
        self._stream_reply = None
        self._parser = None
        reply.deleteLater()
        if not self._running:
            return
        if error not in (
            QNetworkReply.NetworkError.NoError,
            QNetworkReply.NetworkError.OperationCanceledError,
        ):
            logger.warning("原生字幕 SSE 中斷: %s", error.name)
        # Require sustained activity so a stream that sends one frame and closes still backs off.
        if self._stream_activity.isValid() and self._stream_activity.hasExpired(STREAM_HEALTHY_MS):
            self._reconnect_attempt = 0
        self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        self.connectionStateChanged.emit("reconnecting")
        delays = (1000, 2000, 4000, 8000, 10000)
        delay = delays[min(self._reconnect_attempt, len(delays) - 1)]
        self._reconnect_attempt += 1
        logger.info("字幕 SSE 將於 %s 毫秒後重新連線", delay)
        self._schedule_poll(delay)
