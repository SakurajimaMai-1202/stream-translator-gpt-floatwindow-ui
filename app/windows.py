"""
PyQt6 視窗管理器
提供三個主要視窗：Home, Settings, FloatingSubtitle
"""

import sys
import base64
from pathlib import Path
from urllib.parse import quote
from time import monotonic
from PyQt6.QtWidgets import QMainWindow, QWidget, QVBoxLayout, QApplication, QFileDialog
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWebEngineCore import (
    QWebEnginePage, QWebEngineSettings, QWebEngineScript,
    QWebEngineProfile, QWebEngineUrlRequestInterceptor,
)
from PyQt6.QtWebChannel import QWebChannel
from PyQt6.QtCore import Qt, QUrl, QTimer, QPoint, QRect, QEvent, QObject, pyqtSlot, pyqtSignal
from PyQt6.QtGui import QIcon, QCursor, QMouseEvent, QWheelEvent, QKeyEvent, QColor, QDesktopServices
import logging

import ui_perf
from webview_engine import allowed_origins, resolve_engine
from backend.core.admin_auth import TOKEN_HEADER, get_admin_token

logger = logging.getLogger(__name__)


class AdminTokenInterceptor(QWebEngineUrlRequestInterceptor):
    """只向本機管理後端與開發前端的指定 origin 傳送權杖。"""

    def __init__(self, token: str, backend_port: int, frontend_port: int | None = None):
        super().__init__(QWebEngineProfile.defaultProfile())
        self._origins = allowed_origins(backend_port, frontend_port)
        self._token = token.encode("utf-8")

    def interceptRequest(self, info):
        url = info.requestUrl()
        origin = (url.scheme().lower(), url.host().lower(), url.port(80))
        if origin in self._origins:
            info.setHttpHeader(TOKEN_HEADER.encode("ascii"), self._token)


class SubtitleBridge(QObject):
    """JavaScript 與 Python 之間的橋接"""
    
    openSettings = pyqtSignal()
    closeRequested = pyqtSignal()
    mousePassthroughRequested = pyqtSignal(bool)
    
    @pyqtSlot()
    def requestOpenSettings(self):
        """從 JavaScript 呼叫以打開設定視窗"""
        logger.info("收到打開設定視窗請求")
        self.openSettings.emit()

    @pyqtSlot()
    def requestCloseWindow(self):
        """從 JavaScript 呼叫以關閉字幕視窗"""
        logger.info("收到關閉字幕視窗請求")
        self.closeRequested.emit()

    @pyqtSlot(bool)
    def setMousePassthrough(self, enabled: bool):
        self.mousePassthroughRequested.emit(bool(enabled))


class HomeBridge(QObject):
    """主頁橋接：開啟字幕視窗、檔案選擇、複製到剪貼簿"""

    openSubtitleWindowRequested = pyqtSignal()
    subtitleSettingsUpdated = pyqtSignal(str)
    recordingStateUpdated = pyqtSignal(bool)
    appUpdateRequested = pyqtSignal(str, str)

    def __init__(self, parent=None, base_url: str = ""):
        super().__init__(parent)
        self.is_recording = False
        self.base_url = base_url.rstrip("/")

    @pyqtSlot(result=bool)
    def openInBrowser(self) -> bool:
        """以本次啟動的 token 在系統瀏覽器登入管理介面（寫入 HttpOnly cookie）。"""
        token = get_admin_token()
        if not self.base_url or not token:
            logger.warning("無法在瀏覽器開啟：缺少後端位址或管理 token")
            return False
        url = QUrl(f"{self.base_url}/api/auth/session?token={quote(token, safe='')}")
        if not QDesktopServices.openUrl(url):
            logger.warning("系統瀏覽器開啟失敗")
            return False
        logger.info("已在系統瀏覽器開啟管理介面")
        return True

    @pyqtSlot()
    def openSubtitleWindow(self):
        """從 JavaScript 呼叫以開啟字幕視窗"""
        logger.info("收到開啟字幕視窗請求")
        self.openSubtitleWindowRequested.emit()

    @pyqtSlot(str)
    def updateNativeSubtitleSettings(self, payload: str):
        self.subtitleSettingsUpdated.emit(payload)

    @pyqtSlot(bool)
    def updateNativeRecordingState(self, is_recording: bool):
        self.is_recording = bool(is_recording)
        self.recordingStateUpdated.emit(self.is_recording)

    @pyqtSlot(str, str)
    def applyAppUpdate(self, plan_path: str, updater_path: str):
        """Hand a verified update plan to the native application lifecycle."""
        self.appUpdateRequested.emit(plan_path, updater_path)

    @pyqtSlot(result=str)
    def chooseLocalFile(self) -> str:
        """開啟原生檔案選擇器，回傳可交給後端使用的完整路徑。

        WebView 中的 HTML ``input[type=file]`` 只能取得檔名，無法取得
        Windows 本機的絕對路徑；本地檔案轉譯需要完整路徑，因此由 Qt
        橋接直接呼叫原生 QFileDialog。
        """
        file_path, _ = QFileDialog.getOpenFileName(
            None,
            "選擇要轉譯的影音檔案",
            "",
            "影音檔案 (*.mp4 *.mkv *.webm *.avi *.mov *.mp3 *.wav *.m4a *.flac *.ogg *.aac *.wma);;所有檔案 (*.*)",
        )
        return file_path or ""

    @pyqtSlot(str, str, result=str)
    def chooseFolder(self, title: str, start_dir: str) -> str:
        directory = start_dir if Path(start_dir).is_dir() else ""
        return QFileDialog.getExistingDirectory(None, title, directory) or ""

    @pyqtSlot(str, str, str, result=str)
    def chooseFile(self, title: str, start_dir: str, name_filter: str) -> str:
        directory = start_dir if Path(start_dir).is_dir() else ""
        file_path, _ = QFileDialog.getOpenFileName(None, title, directory, name_filter)
        return file_path or ""

    @pyqtSlot(str, result=bool)
    def copyToClipboard(self, text: str) -> bool:
        """從 JavaScript 呼叫以將文字複製到系統剪貼簿"""
        try:
            clipboard = QApplication.clipboard()
            clipboard.setText(text)
            logger.info(f"已複製到剪貼簿: {text[:80]}")
            return True
        except Exception as e:
            logger.error(f"複製到剪貼簿失敗: {e}")
            return False

    @pyqtSlot(str, str, result=str)
    def saveTextFile(self, suggested_name: str, content: str) -> str:
        """Open a native Save As dialog and persist UTF-8 text."""
        safe_name = Path(str(suggested_name or "diagnostics.json")).name
        file_path, _ = QFileDialog.getSaveFileName(
            None,
            "儲存診斷報告",
            str(Path.home() / "Downloads" / safe_name),
            "JSON 檔案 (*.json);;所有檔案 (*.*)",
        )
        if not file_path:
            return ""
        destination = Path(file_path)
        if not destination.suffix:
            destination = destination.with_suffix(".json")
        try:
            destination.write_text(content, encoding="utf-8")
            logger.info("診斷報告已儲存: %s", destination)
            return str(destination)
        except Exception as exc:
            logger.exception("儲存診斷報告失敗")
            return f"ERROR:{exc}"


    @pyqtSlot(str, str, result=str)
    def saveBinaryFile(self, suggested_name: str, base64_content: str) -> str:
        """Open a native Save As dialog and persist a base64-encoded ZIP."""
        try:
            safe_name = Path(str(suggested_name or "logs.zip")).name
            file_path, _ = QFileDialog.getSaveFileName(
                None, "儲存 Log", str(Path.home() / "Downloads" / safe_name),
                "ZIP 壓縮檔 (*.zip)",
            )
            if not file_path:
                return ""
            destination = Path(file_path)
            if not destination.suffix:
                destination = destination.with_suffix(".zip")
            destination.write_bytes(base64.b64decode(base64_content, validate=True))
            logger.info("Log 已儲存: %s", destination)
            return str(destination)
        except Exception as exc:
            logger.exception("儲存 Log 失敗")
            return f"ERROR:{exc}"


class WebViewWindow(QMainWindow):
    initialLoadFinished = pyqtSignal(bool)
    """通用 WebView 視窗基類"""
    
    def __init__(self, title: str, url: str, width: int = 1200, height: int = 800, defer_webview: bool = False):
        super().__init__()
        self._initial_load_emitted = False
        self.setWindowOpacity(0.0)
        self.setWindowTitle(title)
        app = QApplication.instance()
        if app is not None:
            icon = app.windowIcon()
            if not icon.isNull():
                self.setWindowIcon(icon)
        self.resize(width, height)
        
        # 設定視窗背景色為深色，避免載入或重新繪製時的白屏閃爍
        self.setStyleSheet("background-color: #0f172a;")
        
        self._target_url = url
        if not defer_webview:
            self._build_qt_view()

    def _build_qt_view(self):
        # 建立 WebView
        self.web_view = QWebEngineView()
        self.web_view.setPage(CustomWebPage(self.web_view))
        self.web_view.setVisible(True)
        self._qt_frames_tracked = False
        self._render_reload_attempts = 0
        self._last_render_reload_at = 0.0
        self.web_view.page().renderProcessTerminated.connect(self._on_render_process_terminated)
        self.web_view.loadFinished.connect(self._on_load_finished)
        self.web_view.setZoomFactor(1.0)
        # 設定 WebView 背景也為深色 (會被頁面 CSS 覆蓋，但防止空頁面閃爍)
        self.web_view.setStyleSheet("background-color: #0f172a;")
        self.web_view.page().setBackgroundColor(QColor("#0f172a"))
        
        # 設定
        settings = self.web_view.settings()
        settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.LocalStorageEnabled, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.JavascriptEnabled, True)

        # 在 Qt 層鎖定縮放，避免原生下拉/彈窗層的 Ctrl+Wheel 造成畫面持續放大
        self.web_view.installEventFilter(self)
        if self.web_view.focusProxy():
            self.web_view.focusProxy().installEventFilter(self)

        # 保險機制：定時校正 zoomFactor，覆蓋原生層可能漏攔截的縮放改動
        self._zoom_guard_timer = QTimer(self)
        self._zoom_guard_timer.setInterval(250)
        self._zoom_guard_timer.timeout.connect(self._enforce_zoom_factor)
        self._zoom_guard_timer.start()
        
        self.setCentralWidget(self.web_view)
        
        # 延遲載入 URL（確保服務已啟動）
        QTimer.singleShot(500, self._load_url)
        QTimer.singleShot(4000, self._show_web_view_if_hidden)
        
    def _load_url(self):
        """載入 URL"""
        logger.info(f"載入 URL: {self._target_url}")
        self.web_view.setUrl(QUrl(self._target_url))
        self._enforce_zoom_factor()

    def _on_load_finished(self, ok: bool):
        if not ok:
            logger.warning(f"[WebView] Initial page load did not finish cleanly: {self._target_url}")
        self._enforce_zoom_factor()
        self.web_view.setVisible(True)
        self.setWindowOpacity(1.0)
        self.web_view.update()
        self.web_view.repaint()
        if not getattr(self, "_qt_frames_tracked", False):
            self._qt_frames_tracked = True
            ui_perf.track_presented_frames(self.web_view.focusProxy(), self.windowTitle())
        if not self._initial_load_emitted:
            self._initial_load_emitted = True
            self.initialLoadFinished.emit(ok)

    def _show_web_view_if_hidden(self):
        if not self.web_view.isVisible():
            logger.warning("[WebView] Showing view after startup fallback timeout")
            self.web_view.setVisible(True)
        if self.windowOpacity() < 1.0:
            self.setWindowOpacity(1.0)

    def _should_block_zoom_key(self, event: QKeyEvent) -> bool:
        """判斷是否為縮放快捷鍵 (Ctrl/Meta + +/-/=0)"""
        if not (event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier)):
            return False

        key = event.key()
        return key in (
            Qt.Key.Key_Plus,
            Qt.Key.Key_Minus,
            Qt.Key.Key_Equal,
            Qt.Key.Key_0,
        )

    def _on_render_process_terminated(self, terminationStatus, exitCode):
        """處理網頁渲染程序異常終止 (如 GPU 崩潰、記憶體不足)，嘗試自動重新整理"""
        status_str = "Unknown"
        try:
            status_str = terminationStatus.name
        except AttributeError:
            status_str = str(terminationStatus)
        logger.error(f"[WebView] 網頁渲染程序異常終止 (Status: {status_str}, Exit Code: {exitCode})")

        now = monotonic()
        if now - self._last_render_reload_at > 30:
            self._render_reload_attempts = 0
        self._last_render_reload_at = now
        self._render_reload_attempts += 1

        if self._render_reload_attempts > 2:
            logger.error("[WebView] Render process keeps terminating; automatic reload paused to avoid flicker")
            return

        QTimer.singleShot(1200, self.web_view.reload)

    def _enforce_zoom_factor(self):
        """強制保持縮放倍率為 1，避免原生下拉/彈窗層改動頁面縮放"""
        current = self.web_view.zoomFactor()
        if abs(current - 1.0) > 1e-6:
            logger.warning(f"偵測到 zoomFactor={current:.3f}，已重設為 1.0")
            self.web_view.setZoomFactor(1.0)

    def eventFilter(self, obj, event):
        """攔截 WebEngine 原生縮放事件（DOM 層攔截不到的情境）"""
        # Ctrl + 滾輪縮放
        if event.type() == QEvent.Type.Wheel and isinstance(event, QWheelEvent):
            if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                self._enforce_zoom_factor()
                return True

        # Ctrl + +/-/= / 0
        if event.type() == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
            if self._should_block_zoom_key(event):
                self._enforce_zoom_factor()
                return True

        return super().eventFilter(obj, event)


class CustomWebPage(QWebEnginePage):
    """自訂 WebPage 用於處理控制台訊息"""

    def createWindow(self, window_type):
        """Send links requesting a new window to the system browser."""
        return ExternalLinkPage(self)
    
    def javaScriptConsoleMessage(self, level, message, lineNumber, sourceID):
        """捕獲 JavaScript 控制台訊息"""
        ui_perf.record_console_message()
        log_levels = {
            QWebEnginePage.JavaScriptConsoleMessageLevel.InfoMessageLevel: logger.debug,
            QWebEnginePage.JavaScriptConsoleMessageLevel.WarningMessageLevel: logger.warning,
            QWebEnginePage.JavaScriptConsoleMessageLevel.ErrorMessageLevel: logger.error
        }
        log_func = log_levels.get(level, logger.debug)
        log_func(f"[WebView Console] {message} (Line: {lineNumber})")


class ExternalLinkPage(QWebEnginePage):
    """Temporary page used only to capture target=_blank navigation."""

    def acceptNavigationRequest(self, url, navigation_type, is_main_frame):
        if url.scheme() in ("http", "https"):
            if not QDesktopServices.openUrl(url):
                logger.warning("Failed to open external URL: %s", url.toString())
            self.deleteLater()
        return False


def clamp_frame_rect(frame: QRect, available: QRect) -> QRect:
    """Fit a frame inside the screen's work area, preserving its position if possible."""
    width = min(frame.width(), available.width())
    height = min(frame.height(), available.height())
    x = max(available.left(), min(frame.x(), available.right() - width + 1))
    y = max(available.top(), min(frame.y(), available.bottom() - height + 1))
    return QRect(x, y, width, height)


def saved_window_state(geometry: QRect, frame_offset: QPoint, maximized: bool) -> dict:
    """Store a frame position and a client size for move() and resize()."""
    position = geometry.topLeft() - frame_offset
    return {
        'x': position.x(),
        'y': position.y(),
        'width': geometry.width(),
        'height': geometry.height(),
        'maximized': maximized,
    }


class HomeWindow(WebViewWindow):
    """主視窗（首頁）"""

    def __init__(self, base_url: str = "http://localhost:5173", config_manager=None, on_open_subtitle=None, engine=None, backend_port=8010, frontend_port=None, token=""):
        self._wv2 = None
        self.engine = engine or resolve_engine(None, "")
        self._pending_scripts = []
        self._page_ready = False
        self.config_manager = config_manager
        width, height = 1287, 917
        x, y = None, None
        self._restore_maximized = False
        self._initial_geometry_pending = True
        self._normal_frame_offset = None
        
        if config_manager:
            try:
                ui_config = config_manager.get_config().get('ui', {})
                windows_config = ui_config.get('windows', {})
                main_config = windows_config.get('main_window', {})
                width = main_config.get('width', 1287)
                height = main_config.get('height', 917)
                x = main_config.get('x', None)
                y = main_config.get('y', None)
                self._restore_maximized = main_config.get('maximized', False) is True
            except Exception as e:
                logger.error(f"讀取主視窗配置失敗: {e}")

        super().__init__(
            title="Stream Translator",
            url=f"{base_url}/",
            width=width,
            height=height,
            defer_webview=self.engine == "webview2",
        )

        self._saved_frame_position = None
        if x is not None and y is not None:
            self._saved_frame_position = QPoint(x, y)
            self.move(self._saved_frame_position)

        self._on_open_subtitle = on_open_subtitle

        self.bridge = HomeBridge(self, base_url=base_url)
        if callable(self._on_open_subtitle):
            self.bridge.openSubtitleWindowRequested.connect(self._handle_open_subtitle)
        if self.engine == "webview2":
            try:
                from webview2_host import WebView2Host
                self._wv2 = WebView2Host(self, self._target_url, self.bridge,
                                       allowed_origins(backend_port, frontend_port), token)
                self.setCentralWidget(self._wv2)
                self._wv2.failed.connect(self._fallback_to_qt)
                self._wv2.loadFinished.connect(self._on_wv2_load_finished)
                self._wv2.loadStarted.connect(self._page_loading)
                QTimer.singleShot(0, self._wv2.start)
                QTimer.singleShot(4000, self._show_home_if_hidden)
            except Exception as exc:
                self._fallback_to_qt(str(exc))
        else:
            self._connect_qt_bridge()
        logger.info("主視窗 WebView 引擎：%s", self.engine)

    def showEvent(self, event):
        super().showEvent(event)
        if self._initial_geometry_pending:
            self._initial_geometry_pending = False
            # Let the native frame settle while the window is still transparent.
            QTimer.singleShot(0, self._finish_geometry_restore)

    def _finish_geometry_restore(self):
        if not self.isVisible():
            self._initial_geometry_pending = True
            return

        client = self.geometry()
        native_frame = self.frameGeometry()
        frame = QRect(native_frame)
        if self._saved_frame_position is not None:
            frame.moveTopLeft(self._saved_frame_position)
        screen = QApplication.screenAt(frame.center()) or QApplication.primaryScreen()
        if screen is not None:
            fitted = clamp_frame_rect(frame, screen.availableGeometry())
            self.resize(
                fitted.width() - (native_frame.width() - client.width()),
                fitted.height() - (native_frame.height() - client.height()),
            )
            self.move(fitted.topLeft())

        self._normal_frame_offset = self.geometry().topLeft() - self.frameGeometry().topLeft()
        if self._restore_maximized:
            self.showMaximized()

    def _show_home_if_hidden(self):
        try:
            if self.windowOpacity() < 1.0:
                self.setWindowOpacity(1.0)
        except RuntimeError:
            # The Qt window may have been deleted before the timer fires.
            pass

    def _connect_qt_bridge(self):
        self.channel = QWebChannel(self)
        self.channel.registerObject("pyqt", self.bridge)
        self.web_view.page().setWebChannel(self.channel)
        self._inject_home_webchannel_scripts()
        self.web_view.loadFinished.connect(self._page_loaded)
        self.web_view.loadStarted.connect(self._page_loading)

    def _fallback_to_qt(self, reason):
        if self.engine == "qtwebengine":
            return
        logger.warning("WebView2 無法繼續，退回 Qt WebEngine：%s", reason)
        if self._wv2 is not None:
            self._wv2.shutdown()
            self._wv2 = None
        self.engine = "qtwebengine"
        self._page_ready = False
        self._build_qt_view()
        self._connect_qt_bridge()
        logger.info("主視窗 WebView 引擎：qtwebengine")

    def _on_wv2_load_finished(self, ok):
        if ok:
            self.setWindowOpacity(1.0)
            if not self._initial_load_emitted:
                self._initial_load_emitted = True
                self.initialLoadFinished.emit(True)
        self._page_loaded(ok)

    def _page_loading(self):
        self._page_ready = False

    def _page_loaded(self, ok):
        if ok:
            self._page_ready = True
            pending, self._pending_scripts = self._pending_scripts, []
            for script in pending:
                self.run_javascript(script)

    def run_javascript(self, script):
        if not self._page_ready:
            self._pending_scripts.append(script)
        elif self._wv2 is not None:
            self._wv2.run_javascript(script)
        else:
            self.web_view.page().runJavaScript(script)

    def close_webview(self):
        if self._wv2 is not None:
            self._wv2.shutdown()

    def nativeEvent(self, event_type, message):
        if self._wv2 is not None:
            self._wv2.native_event(message)
        # PyQt6 的 super().nativeEvent 會造成 access violation；這裡只觀察訊息，不攔截。
        return False, 0

    def closeEvent(self, event):
        """關閉視窗時儲存大小與位置"""
        self._save_window_geometry()
        self.close_webview()
        super().closeEvent(event)

    def _save_window_geometry(self):
        """儲存主視窗位置和大小到配置"""
        if not self.config_manager:
            return
        
        try:
            geometry = self.geometry()
            frame_offset = geometry.topLeft() - self.frameGeometry().topLeft()
            maximized = self.isMaximized()
            if maximized or self.isMinimized():
                geometry = self.normalGeometry()
                # Use the offset measured in the normal state when available.
                if self._normal_frame_offset is not None:
                    frame_offset = self._normal_frame_offset
            window_config = saved_window_state(geometry, frame_offset, maximized)
            
            self.config_manager.save_window_state('main_window', window_config)
            logger.info(f"已儲存主視窗配置: {window_config}")
        except Exception as e:
            logger.error(f"儲存主視窗配置失敗: {e}")

    def _handle_open_subtitle(self):
        if callable(self._on_open_subtitle):
            self._on_open_subtitle()

    def _inject_home_webchannel_scripts(self):
        """注入 WebChannel 腳本，建立 window.pyqt"""
        qwebchannel_script = QWebEngineScript()
        qwebchannel_script.setSourceUrl(QUrl("qrc:///qtwebchannel/qwebchannel.js"))
        qwebchannel_script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
        qwebchannel_script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
        qwebchannel_script.setRunsOnSubFrames(False)
        self.web_view.page().scripts().insert(qwebchannel_script)

        init_script = QWebEngineScript()
        init_script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentReady)
        init_script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
        init_script.setRunsOnSubFrames(False)
        init_script.setSourceCode(
            """
            (function () {
              if (window.qt && window.qt.webChannelTransport) {
                new QWebChannel(window.qt.webChannelTransport, function (channel) {
                  window.pyqt = channel.objects.pyqt;
                });
              }
            })();
            """
        )
        self.web_view.page().scripts().insert(init_script)


class SettingsWindow(WebViewWindow):
    """設定視窗"""
    
    def __init__(self, base_url: str = "http://localhost:5173"):
        super().__init__(
            title="設定",
            url=f"{base_url}/settings",
            width=1200,
            height=800
        )


class FloatingSubtitleWindow(WebViewWindow):
    """浮動字幕視窗"""
    
    def __init__(self, base_url: str = "http://localhost:5173", config_manager=None, on_open_settings=None):
        # 不呼叫 super().__init__ 以自定義佈局
        QMainWindow.__init__(self)
        self._initial_load_emitted = False
        self.setWindowOpacity(0.0)
        
        self.config_manager = config_manager
        self._geometry_tracking_ready = False
        self._geometry_save_timer = QTimer(self)
        self._geometry_save_timer.setSingleShot(True)
        self._geometry_save_timer.setInterval(250)
        self._geometry_save_timer.timeout.connect(self._save_window_geometry)
        self.setWindowTitle("字幕")
        app = QApplication.instance()
        if app is not None:
            icon = app.windowIcon()
            if not icon.isNull():
                self.setWindowIcon(icon)
        
        # 從配置載入位置和大小
        if config_manager:
            ui_config = config_manager.get_config().get('ui', {})
            windows_config = ui_config.get('windows', {})
            subtitle_config = windows_config.get('floating_subtitle', {})
            
            width = subtitle_config.get('width', 800)
            height = subtitle_config.get('height', 300)
            
            self.resize(width, height)
            if isinstance(subtitle_config.get('x'), (int, float)) and isinstance(subtitle_config.get('y'), (int, float)):
                self.move(int(subtitle_config['x']), int(subtitle_config['y']))
            else:
                screen = QApplication.primaryScreen()
                if screen is not None:
                    area = screen.availableGeometry()
                    margin = min(80, max(24, area.height() // 12))
                    self.move(area.x() + (area.width() - width) // 2,
                              area.y() + max(0, area.height() - height - margin))
        else:
            self.resize(800, 300)
        
        self.setMinimumSize(200, 100)
        self.setMouseTracking(True)
        
        # 設定為無邊框、置頂視窗
        self.setWindowFlags(
            Qt.WindowType.Window |
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.WindowStaysOnTopHint |
            Qt.WindowType.Tool  # 工具視窗，不出現在工作列
        )
        initial_passthrough = bool(config_manager.get_config().get('subtitle_settings', {}).get('mousePassthrough', False)) if config_manager else False
        self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, initial_passthrough)
        
        # 設定背景透明
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setStyleSheet("background-color: transparent;")
        
        # 建立容器與佈局
        self.container = QWidget()
        self.container.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
        self.container.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.container.setStyleSheet("background-color: transparent;")
        self.layout = QVBoxLayout(self.container)
        self.layout.setContentsMargins(0, 0, 0, 0) # 移除邊距，WebView 填滿
        
        # 建立 WebView
        self.web_view = QWebEngineView()
        self.web_view.setPage(CustomWebPage(self.web_view))
        self.web_view.setVisible(True)
        self._render_reload_attempts = 0
        self._last_render_reload_at = 0.0
        self.web_view.page().renderProcessTerminated.connect(self._on_render_process_terminated)
        self.web_view.loadFinished.connect(self._on_load_finished)
        self.web_view.setZoomFactor(1.0)
        self.web_view.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.web_view.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
        self.web_view.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.web_view.setStyleSheet("background-color: transparent;")
        self.web_view.page().setBackgroundColor(QColor(Qt.GlobalColor.transparent))
        
        # 設定 WebChannel 以便與 JavaScript 通訊
        self.channel = QWebChannel()
        self.bridge = SubtitleBridge()
        self.channel.registerObject("bridge", self.bridge)
        self.web_view.page().setWebChannel(self.channel)
        
        # 連接橋接信號
        self.bridge.openSettings.connect(self._open_settings_window)
        self.bridge.closeRequested.connect(self._handle_close_requested)
        self.bridge.mousePassthroughRequested.connect(self._set_mouse_passthrough)
        
        # 設定視窗引用
        self._on_open_settings = on_open_settings
        self.base_url = base_url
        
        # 安裝事件過濾器以處理 WebView 上的滑鼠事件
        self.web_view.installEventFilter(self)
        # 嘗試在 focusProxy 上安裝過濾器（這通常是接收輸入的實際 Widget）
        if self.web_view.focusProxy():
            self.web_view.focusProxy().installEventFilter(self)
            
        # 設定 WebView 權限
        settings = self.web_view.settings()
        settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.LocalStorageEnabled, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.JavascriptEnabled, True)
        
        self.layout.addWidget(self.web_view)
        self.setCentralWidget(self.container)
        
        # 延遲載入 URL
        self._target_url = f"{base_url}/subtitle"
        QTimer.singleShot(500, self._load_url)
        QTimer.singleShot(4000, self._show_web_view_if_hidden)
        
        # 延遲安裝事件過濾器，確保子元件已建立
        QTimer.singleShot(1000, self._install_event_filter)
        
        # 移動與縮放狀態
        self._drag_pos = None
        self._resize_edge = None
        self._margin = 10
        self._geometry_tracking_ready = True

    def _install_event_filter(self):
        """遞迴安裝事件過濾器到所有子元件"""
        def install_recursive(widget):
            widget.installEventFilter(self)
            for child in widget.children():
                if isinstance(child, QWidget):
                    install_recursive(child)
        
        install_recursive(self.web_view)
        logger.info("已安裝事件過濾器到 WebView 及其子元件")

    def _set_mouse_passthrough(self, enabled: bool):
        if bool(self.windowFlags() & Qt.WindowType.WindowTransparentForInput) == enabled:
            return
        was_visible = self.isVisible()
        self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, enabled)
        if was_visible:
            self.show()
    
    def _open_settings_window(self):
        """打開設定視窗"""
        if callable(self._on_open_settings):
            self._on_open_settings()

    def _handle_close_requested(self):
        """處理字幕視窗關閉請求"""
        # 儲存視窗位置和大小
        self._save_window_geometry()
        self.hide()

    def eventFilter(self, obj, event):
        """處理 WebView 的滑鼠事件"""
        if event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseMove, QEvent.Type.MouseButtonRelease):
            # 確保 event 是滑鼠事件
            if not isinstance(event, QMouseEvent):
                return super().eventFilter(obj, event)

            global_pos = event.globalPosition().toPoint()
            local_pos = self.mapFromGlobal(global_pos)
            
            if event.type() == QEvent.Type.MouseButtonPress:
                if event.button() == Qt.MouseButton.LeftButton:
                    edge = self._check_edge(local_pos)
                    if edge:
                        self._resize_edge = edge
                        return True  # 攔截縮放操作
                    else:
                        self._drag_pos = global_pos - self.frameGeometry().topLeft()
                        # 不攔截拖曳的 Press，讓 WebView 處理按鈕點擊
            
            elif event.type() == QEvent.Type.MouseMove:
                # 處理縮放
                if self._resize_edge:
                    self._handle_resize(global_pos)
                    return True
                
                # 處理拖曳
                if self._drag_pos:
                    # 只有移動超過一定距離才視為拖曳，避免誤觸
                    start_pos = self.frameGeometry().topLeft() + self._drag_pos
                    if (global_pos - start_pos).manhattanLength() > 5 or self.cursor().shape() == Qt.CursorShape.ArrowCursor: 
                         self.move(global_pos - self._drag_pos)
                         return True
                    
                # 更新游標
                self._update_cursor(self._check_edge(local_pos))
                
            elif event.type() == QEvent.Type.MouseButtonRelease:
                if self._resize_edge or self._drag_pos:
                    self._resize_edge = None
                    self._drag_pos = None
                    self.setCursor(Qt.CursorShape.ArrowCursor)
                    # 儲存視窗位置和大小
                    self._save_window_geometry()
                    # 不攔截，確保釋放事件傳遞給 WebView
                        
        return super().eventFilter(obj, event)

    def _load_url(self):
        """載入 URL"""
        logger.info(f"載入 URL: {self._target_url}")
        self.web_view.setUrl(QUrl(self._target_url))
        self.web_view.setZoomFactor(1.0)

    def _on_load_finished(self, ok: bool):
        WebViewWindow._on_load_finished(self, ok)
        QTimer.singleShot(100, self._trigger_initial_repaint)

    def _trigger_initial_repaint(self):
        """觸發一次首幀重繪，提升首次顯示穩定性"""
        self.web_view.update()
        self.web_view.repaint()
        self.web_view.page().runJavaScript("window.dispatchEvent(new Event('resize'));")
        
    def _check_edge(self, pos: QPoint):
        """檢查滑鼠是否在邊緣"""
        r = self.rect()
        x, y, w, h = pos.x(), pos.y(), r.width(), r.height()
        edge = 0
        
        if x < self._margin: edge |= 1  # Left
        if x > w - self._margin: edge |= 2  # Right
        if y < self._margin: edge |= 4  # Top
        if y > h - self._margin: edge |= 8  # Bottom
        
        return edge

    def _update_cursor(self, edge):
        """更新游標樣式"""
        cursors = {
            0: Qt.CursorShape.ArrowCursor,
            1: Qt.CursorShape.SizeHorCursor,
            2: Qt.CursorShape.SizeHorCursor,
            4: Qt.CursorShape.SizeVerCursor,
            8: Qt.CursorShape.SizeVerCursor,
            5: Qt.CursorShape.SizeFDiagCursor,
            6: Qt.CursorShape.SizeBDiagCursor,
            9: Qt.CursorShape.SizeBDiagCursor,
            10: Qt.CursorShape.SizeFDiagCursor
        }
        # 只有當游標真正改變時才設定，避免閃爍
        current_cursor = self.cursor().shape()
        target_cursor = cursors.get(edge, Qt.CursorShape.ArrowCursor)
        if current_cursor != target_cursor:
            self.setCursor(target_cursor)

    def _handle_resize(self, global_pos: QPoint):
        """處理視窗縮放邏輯"""
        rect = self.geometry()
        
        if self._resize_edge & 1: # Left
            rect.setLeft(global_pos.x())
        if self._resize_edge & 2: # Right
            rect.setRight(global_pos.x())
        if self._resize_edge & 4: # Top
            rect.setTop(global_pos.y())
        if self._resize_edge & 8: # Bottom
            rect.setBottom(global_pos.y())
        
        # 確保不小於最小值
        if rect.width() >= self.minimumWidth() and rect.height() >= self.minimumHeight():
            self.setGeometry(rect)

    def mousePressEvent(self, event):
        # 備用，如果事件沒有被過濾器攔截（例如點擊到非 WebView 區域，雖然這裡沒有）
        super().mousePressEvent(event)
    
    def mouseMoveEvent(self, event):
         super().mouseMoveEvent(event)
    
    def mouseReleaseEvent(self, event):
         super().mouseReleaseEvent(event)

    def moveEvent(self, event):
        super().moveEvent(event)
        self._schedule_geometry_save()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._schedule_geometry_save()

    def closeEvent(self, event):
        self._geometry_save_timer.stop()
        self._save_window_geometry()
        super().closeEvent(event)

    def _schedule_geometry_save(self):
        if self._geometry_tracking_ready and self.config_manager:
            self._geometry_save_timer.start()
    
    def _save_window_geometry(self):
        """儲存視窗位置和大小到配置"""
        if not self.config_manager:
            return
        
        try:
            geometry = self.geometry()
            window_config = {
                'x': geometry.x(),
                'y': geometry.y(),
                'width': geometry.width(),
                'height': geometry.height(),
                'visible': self.isVisible()
            }
            
            self.config_manager.save_window_state('floating_subtitle', window_config)
            logger.debug(f"已儲存字幕視窗配置: {window_config}")
        except Exception as e:
            logger.error(f"儲存字幕視窗配置失敗: {e}")
