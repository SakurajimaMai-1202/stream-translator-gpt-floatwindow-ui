"""
UI2 主程式
PyQt6 + WebView + FastAPI 整合啟動器
"""

import os
import sys
import json
import logging
import socket
import threading
import subprocess
from pathlib import Path

# A frozen Qt application can be launched from terminals that already expose
# another product's Qt DLLs on PATH (Poppler, GIS tools, IDEs, and so on).
# Pin our private Qt directory before importing PyQt so Windows cannot satisfy
# QtWidgets dependencies with an incompatible external Qt installation.
_packaged_dll_directories = []
if getattr(sys, "frozen", False):
    _bundle_root = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    _qt_bin = _bundle_root / "PyQt6" / "Qt6" / "bin"
    if _qt_bin.is_dir():
        os.environ["PATH"] = str(_qt_bin) + os.pathsep + os.environ.get("PATH", "")
        if hasattr(os, "add_dll_directory"):
            _packaged_dll_directories.append(os.add_dll_directory(str(_qt_bin)))

from PyQt6.QtWidgets import QApplication, QMessageBox
from PyQt6.QtCore import QTimer, Qt
from PyQt6.QtGui import QIcon

# The updater and release build invoke this mode to prove that the frozen
# Python runtime and every GUI DLL needed during startup can be loaded.  Keep
# backend, audio and model stacks out of this fast check, but do import
# WebEngine: QtWidgets alone does not detect a mixed Qt/WebEngine wheel set.
if "--update-health-check" in sys.argv:
    from PyQt6.QtWebEngineCore import QWebEngineProfile  # noqa: F401
    from PyQt6.QtWebEngineWidgets import QWebEngineView  # noqa: F401
    import copy
    from backend.core.config_manager import ConfigManager
    from opencc import OpenCC

    # Verify the dictionary/config resources, not only the Python module.
    if OpenCC("s2twp").convert("软件") != "軟體" or OpenCC("s2tw").convert("软件") != "軟件":
        raise RuntimeError("Packaged OpenCC Traditional Chinese conversion failed")

    # Exercise the packaged API's configuration path without audio, model
    # downloads, or writes to the user's config file.
    manager = ConfigManager.__new__(ConfigManager)
    manager.config_path = Path(sys.executable).parent / "config.yaml"
    probe_config = copy.deepcopy(ConfigManager.DEFAULT_CONFIG)
    probe_config["runtime"]["profile"] = "cpu"
    probe_config["transcription"]["backend"] = "parakeet-ctc-ja"
    probe_config["translation"]["backend"] = "none"
    manager.to_main_args(probe_config)
    sys.exit(0)

from backend.core.admin_auth import TOKEN_HEADER, ensure_admin_token
from backend.core.admin_host import get_admin_host
from backend.core.logging_setup import configure_logging, apply_configured_log_level
from backend.config import settings
import ui_perf
from webview_engine import read_configured_engine, resolve_engine
from webview_rendering import (
    apply_render_mode as apply_webview_render_mode,
    read_configured_render_mode as read_configured_webview_render_mode,
    resolve_render_mode as resolve_webview_render_mode,
)
from services import BackendProcess, FrontendServer
from windows import HomeWindow, SettingsWindow, FloatingSubtitleWindow, AdminTokenInterceptor
from native_subtitle import NativeSubtitleWindow
from native_subtitle_settings_dialog import NativeSubtitleSettingsDialog
from native_subtitle_sse import NativeSubtitleSseClient

# 設定日誌
# 由 UI 啟動器統一在每次開啟時清掉 app/backend/translator stderr 舊檔，避免 log 無限累積。
LOG_FILE = configure_logging("app", reset_log_names=["backend", "translator_stderr", "llama"])
logger = logging.getLogger(__name__)


def resolve_app_icon() -> QIcon:
    """解析可用的應用圖示，支援開發與打包模式。"""
    candidates = []

    if getattr(sys, 'frozen', False):
        exe_path = Path(sys.executable)
        candidates.extend([
            exe_path,  # 直接使用嵌入在 exe 的圖示
            exe_path.parent / "app_icon.ico",
            Path(getattr(sys, '_MEIPASS', exe_path.parent)) / "app_icon.ico",
        ])
    else:
        candidates.append(Path(__file__).parent / "app_icon.ico")

    for candidate in candidates:
        try:
            if not candidate.exists():
                continue
            icon = QIcon(str(candidate))
            if not icon.isNull():
                return icon
        except Exception:
            logger.debug("載入應用圖示失敗", exc_info=True)
            continue

    return QIcon()


class UI2Application:
    """UI2 應用程式管理器"""
    
    def _refresh_log_level(self):
        try:
            try:
                mtime = settings.CONFIG_FILE.stat().st_mtime_ns
            except FileNotFoundError:
                mtime = 0
            if mtime != self._log_config_mtime:
                apply_configured_log_level()
                self._log_config_mtime = mtime
        except Exception:
            logger.debug("Unable to refresh configured log level", exc_info=True)

    def __init__(self, dev_mode: bool = True, disable_gpu: bool = False, webview_engine: str | None = None):
        self.webview_engine = webview_engine or resolve_engine(None, "")
        self.admin_token = ensure_admin_token()
        self.dev_mode = dev_mode
        self.disable_gpu = disable_gpu
        if self.disable_gpu:
            QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
            QApplication.setAttribute(Qt.ApplicationAttribute.AA_UseSoftwareOpenGL)
            logger.info("WebView 使用 Qt Software OpenGL")
        else:
            # 保留 WebEngine 所需的共享上下文，但讓 Qt/Chromium 自動選擇
            # Windows 圖形後端。強制 Desktop OpenGL 可能繞過 Qt 的相容性
            # 選擇，並在部分混合顯卡或透明視窗環境造成合成破圖。
            QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
            logger.info("WebView 使用自動 GPU 相容模式（Qt WebEngine/ANGLE）")
        
        self.app = QApplication(sys.argv)
        self.app.setApplicationName("Stream Translator")
        self._log_config_mtime = None
        self._log_level_timer = QTimer(self.app)
        self._log_level_timer.timeout.connect(self._refresh_log_level)
        self._refresh_log_level()
        self._log_level_timer.start(5000)
        ui_perf.install_if_enabled(self.app)

        # 設定應用程式圖標（支援打包模式）
        app_icon = resolve_app_icon()
        if not app_icon.isNull():
            self.app.setWindowIcon(app_icon)
        
        # 路徑設定
        self.base_dir = Path(__file__).parent
        self.backend_dir = self.base_dir / "backend"
        self.frontend_dir = self.base_dir / "frontend"
        
        # 服務管理
        # 排除已知被翻譯 API 使用的端口（如 8080），從設定讀取
        reserved_ports = self._get_reserved_ports()
        self.backend_port = self._pick_backend_port(8010, reserved=reserved_ports)
        logger.info(f"使用後端端口: {self.backend_port}")
        self.backend = BackendProcess(self.backend_dir, port=self.backend_port)
        self.frontend = None
        self.frontend_port = 5173  # 預設值，實際會在啟動時更新
        
        # 視窗
        self.home_window = None
        self.settings_window = None
        self.subtitle_window = None
        self.subtitle_settings_dialog = None
        self.subtitle_sse_client = None
        
        # 連接信號
        self.backend.started.connect(self._on_backend_started)
        self.backend.error.connect(self._on_backend_error)
        
        # 開發模式需要 Vite 開發伺服器
        if self.dev_mode:
            self.frontend = FrontendServer(self.frontend_dir, port=5173, backend_port=self.backend_port)
            self.frontend.started.connect(self._on_frontend_started)
            self.frontend.error.connect(self._on_frontend_error)
    
    def run(self):
        """啟動應用程式"""
        logger.info("=" * 60)
        logger.info("Stream Translator 啟動中...")
        logger.info(f"開發模式: {self.dev_mode}")
        logger.info(f"App log 檔案: {LOG_FILE}")
        logger.info("=" * 60)
        
        # 啟動後端
        logger.info("啟動 FastAPI 後端...")
        self.backend.start()
        
        # 開發模式啟動前端開發伺服器
        if self.dev_mode:
            logger.info("啟動 Vite 開發伺服器...")
            QTimer.singleShot(2000, lambda: self.frontend.start())
        else:
            # 生產模式等待後端就緒再顯示視窗
            pass
        
        # 執行應用程式
        return self.app.exec()
    
    def _on_backend_started(self):
        """後端啟動成功"""
        logger.info("✅ FastAPI 後端已就緒")
        
        # 如果不是開發模式，直接顯示主視窗
        if not self.dev_mode:
            self._show_main_window()
    
    def _on_backend_error(self, error_msg: str):
        """後端啟動失敗"""
        logger.error(f"❌ 後端啟動失敗: {error_msg}")
        QMessageBox.critical(None, "啟動失敗", f"後端服務啟動失敗：\n{error_msg}")
        self.app.quit()
    
    def _on_frontend_started(self, port: int):
        """前端開發伺服器啟動成功"""
        self.frontend_port = port
        logger.info(f"✅ Vite 開發伺服器已就緒（Port: {port}）")
        self._show_main_window()
    
    def _on_frontend_error(self, error_msg: str):
        """前端啟動失敗"""
        logger.error(f"❌ 前端啟動失敗: {error_msg}")
        QMessageBox.critical(None, "啟動失敗", f"前端開發伺服器啟動失敗：\n{error_msg}")
        self.app.quit()
    
    def _show_main_window(self):
        """顯示主視窗"""
        if self.dev_mode:
            base_url = f"http://localhost:{self.frontend_port}"
        else:
            base_url = f"http://127.0.0.1:{self.backend_port}"

        # 所有視窗使用預設 profile；保留 Python 引用，避免 interceptor 被回收。
        from PyQt6.QtWebEngineCore import QWebEngineProfile
        self.admin_interceptor = AdminTokenInterceptor(
            self.admin_token, self.backend_port,
            self.frontend_port if self.dev_mode else None,
        )
        QWebEngineProfile.defaultProfile().setUrlRequestInterceptor(self.admin_interceptor)
        self.base_url = base_url
        
        logger.info(f"建立主視窗 (Base URL: {base_url})")
        from backend.core.config_manager import ConfigManager
        config_manager = ConfigManager()
        self.home_window = HomeWindow(
            base_url, config_manager=config_manager, on_open_subtitle=self.open_subtitle_window,
            engine=self.webview_engine, backend_port=self.backend_port,
            frontend_port=self.frontend_port if self.dev_mode else None, token=self.admin_token,
        )
        self.home_window.bridge.appUpdateRequested.connect(self._apply_app_update)
        
        # 連接視窗關閉信號到 cleanup
        self.home_window.destroyed.connect(self.cleanup)
        
        self.home_window.show()
        
        logger.info("建立浮動字幕視窗")
        self.open_subtitle_window()
        
        logger.info("=" * 60)
        logger.info("✅ UI2 應用程式啟動完成")
        logger.info("=" * 60)

    def _apply_app_update(self, plan_path: str, updater_path: str):
        """Launch the external updater, then leave the locked application files."""
        try:
            plan = Path(plan_path).resolve()
            updater = Path(updater_path).resolve()
            app_root = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else self.base_dir.resolve()
            update_root = (app_root / ".app-update").resolve()
            if update_root not in plan.parents or not plan.is_file() or not updater.is_file():
                raise RuntimeError("更新交接路徑無效")
            creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            updater_env = os.environ.copy()
            if sys.platform == "win32":
                # The frozen main process prepends its private Qt directory to
                # PATH.  Do not leak that ABI into the standalone updater,
                # which carries and pins its own Qt runtime.
                private_qt = str(_qt_bin.resolve()).casefold() if getattr(sys, "frozen", False) and _qt_bin.is_dir() else ""
                updater_env["PATH"] = os.pathsep.join(
                    entry for entry in updater_env.get("PATH", "").split(os.pathsep)
                    if not private_qt or str(Path(entry).resolve()).casefold() != private_qt
                )
            subprocess.Popen(
                [str(updater), "--plan", str(plan)],
                cwd=str(updater.parent), creationflags=creationflags, env=updater_env,
            )
            logger.info("已啟動外部更新器，主程式準備退出")
            QTimer.singleShot(100, self.app.quit)
        except Exception as exc:
            logger.exception("啟動外部更新器失敗")
            QMessageBox.critical(None, "更新失敗", f"無法啟動更新器：\n{exc}")
    
    def cleanup(self):
        """清理資源"""
        logger.info("清理資源...")
        if self.home_window is not None:
            try:
                self.home_window.close_webview()
            except RuntimeError:
                pass

        if self.subtitle_sse_client is not None:
            self.subtitle_sse_client.stop()
            self.subtitle_sse_client = None
        
        # 停止 llama server
        requests = None
        try:
            import requests
            with requests.Session() as session:
                session.trust_env = False
                response = session.post(
                    f"http://127.0.0.1:{self.backend_port}/api/llama/server/stop",
                    headers={TOKEN_HEADER: self.admin_token},
                    timeout=2
                )
            if response.status_code == 200:
                logger.info("✅ Llama server 已停止")
            else:
                logger.warning(f"停止 Llama server 回應: {response.status_code}")
        except Exception as e:
            if requests is not None and isinstance(e, requests.exceptions.ConnectionError):
                logger.debug("Llama server 未執行或後端已關閉")
            else:
                logger.warning(f"停止 Llama server 失敗: {e}")
        
        # 停止 backend 和 frontend
        if self.backend:
            self.backend.stop()
        if self.frontend:
            self.frontend.stop()

    def open_subtitle_window(self):
        """開啟（或重新開啟）字幕視窗"""
        # 如果視窗存在且可見，只需提升到前面
        if self.subtitle_window is not None and self.subtitle_window.isVisible():
            logger.info("字幕視窗已存在，提升到前面")
            self.subtitle_window.raise_()
            self.subtitle_window.activateWindow()
            return
        
        # 清除舊引用（如果存在）
        if self.subtitle_window is not None:
            logger.info("關閉舊的字幕視窗")
            if self.subtitle_sse_client is not None:
                self.subtitle_sse_client.stop()
                self.subtitle_sse_client = None
            try:
                self.subtitle_window.close()
            except RuntimeError:
                logger.debug("關閉舊字幕視窗失敗", exc_info=True)
                pass
            self.subtitle_window = None
        
        # 建立新視窗。預設使用原生 Qt renderer；必要時可透過環境變數
        # STREAM_TRANSLATOR_USE_WEB_SUBTITLE=1 立即退回舊 WebView。
        logger.info("建立新的字幕視窗")
        # 傳遞 config_manager 給字幕視窗
        from backend.core.config_manager import ConfigManager
        config_manager = ConfigManager()
        use_web_subtitle = os.environ.get("STREAM_TRANSLATOR_USE_WEB_SUBTITLE", "").strip() == "1"
        if use_web_subtitle:
            logger.warning("浮動字幕使用舊 WebView fallback")
            self.subtitle_window = FloatingSubtitleWindow(
                self.base_url, config_manager,
                on_open_settings=self._open_web_subtitle_settings_window,
            )
        else:
            logger.info("浮動字幕使用原生 Qt QPainter renderer")
            self.subtitle_window = NativeSubtitleWindow(
                config_manager,
                on_open_settings=self._open_native_subtitle_settings_window,
                on_stop_translation=self._stop_translation_from_subtitle,
            )
            self.home_window.bridge.subtitleSettingsUpdated.connect(self.subtitle_window.update_settings_json)
            self.home_window.bridge.recordingStateUpdated.connect(self.subtitle_window.update_recording_state)
            self.subtitle_window.update_recording_state(self.home_window.bridge.is_recording)
            # 原生字幕直接連 FastAPI，不繞過 Vite/WebView proxy。
            backend_url = f"http://127.0.0.1:{self.backend_port}"
            self.subtitle_sse_client = NativeSubtitleSseClient(backend_url, self.subtitle_window, token=self.admin_token)
            self.subtitle_sse_client.taskStarted.connect(self.subtitle_window.begin_task)
            self.subtitle_sse_client.asrReadyChanged.connect(self.subtitle_window.update_asr_ready)
            self.subtitle_sse_client.subtitleReceived.connect(self.subtitle_window.update_subtitle_json)
            self.subtitle_window.mousePassthroughChanged.connect(self._on_subtitle_passthrough_changed)
        created_window = self.subtitle_window
        created_client = self.subtitle_sse_client
        self.subtitle_window.destroyed.connect(
            lambda _obj=None, window=created_window, client=created_client:
                self._subtitle_window_destroyed(window, client)
        )
        self.subtitle_window.show()
        if self.subtitle_sse_client is not None:
            self.subtitle_sse_client.start()
        self.subtitle_window.raise_()
        self.subtitle_window.activateWindow()

    def _on_subtitle_passthrough_changed(self, enabled: bool) -> None:
        dialog = self.subtitle_settings_dialog
        if dialog is not None and dialog.isVisible():
            dialog.sync_mouse_passthrough(enabled)
        self._notify_subtitle_passthrough_changed(enabled)

    def _notify_subtitle_passthrough_changed(self, enabled: bool) -> None:
        if self.home_window is not None:
            value = "true" if enabled else "false"
            self.home_window.run_javascript(
                f"window.dispatchEvent(new CustomEvent('native-subtitle-passthrough', {{detail: {value}}}));"
            )

    def _subtitle_window_destroyed(self, window, client):
        # 延遲送達的 destroyed 不得清掉剛重新建立的新字幕視窗。
        if client is not None:
            try:
                client.stop()
            except RuntimeError:
                # client 以視窗為 QObject parent，可能已由 Qt 一併釋放。
                pass
        if self.subtitle_sse_client is client:
            self.subtitle_sse_client = None
        if self.subtitle_window is window:
            self.subtitle_window = None
            if self.subtitle_settings_dialog is not None and self.subtitle_settings_dialog.isVisible():
                self.subtitle_settings_dialog.close()

    def _open_web_subtitle_settings_window(self):
        if self.home_window is None:
            return
        state = self.home_window.windowState()
        self.home_window.setWindowState(state & ~Qt.WindowState.WindowMinimized)
        self.home_window.show()
        self.home_window.raise_()
        self.home_window.activateWindow()
        self.home_window.run_javascript(
            "window.dispatchEvent(new Event('native-open-subtitle-settings'));"
        )

    def _open_native_subtitle_settings_window(self):
        """顯示獨立的字幕外觀設定視窗。"""
        dialog = self.subtitle_settings_dialog
        if dialog is None:
            from backend.core.config_manager import ConfigManager

            dialog = NativeSubtitleSettingsDialog(ConfigManager())
            dialog.settingsChanged.connect(self._apply_native_subtitle_settings_json)
            dialog.destroyed.connect(self._subtitle_settings_dialog_destroyed)
            self.subtitle_settings_dialog = dialog
        else:
            dialog.reload_from_config()
        dialog.setWindowState(dialog.windowState() & ~Qt.WindowState.WindowMinimized)
        dialog.showNormal()
        dialog.raise_()
        dialog.activateWindow()

    def _subtitle_settings_dialog_destroyed(self):
        self.subtitle_settings_dialog = None

    def _apply_native_subtitle_settings_json(self, payload):
        window = self.subtitle_window
        if window is not None and hasattr(window, "update_settings_json"):
            window.update_settings_json(payload)
        try:
            data = json.loads(payload)
        except (TypeError, ValueError):
            return
        if isinstance(data, dict) and "mousePassthrough" in data:
            self._notify_subtitle_passthrough_changed(bool(data["mousePassthrough"]))

    def _stop_translation_from_subtitle(self):
        """背景執行已驗證的後端請求，避免阻塞 Qt。"""
        backend_url = f"http://127.0.0.1:{self.backend_port}"
        token = self.admin_token
        def stop():
            try:
                import requests
                from urllib.parse import quote
                headers = {TOKEN_HEADER: token}
                with requests.Session() as session:
                    session.trust_env = False
                    response = session.get(f"{backend_url}/api/translation/status", headers=headers, timeout=5)
                    response.raise_for_status()
                    for task in response.json().get("tasks", []):
                        try:
                            task_id = quote(str(task["task_id"]), safe="")
                            result = session.delete(f"{backend_url}/api/translation/stop/{task_id}", headers=headers, timeout=5)
                            result.raise_for_status()
                        except Exception:
                            logger.exception("停止翻譯任務失敗")
            except Exception:
                logger.exception("讀取翻譯任務失敗")
        threading.Thread(target=stop, name="subtitle-stop", daemon=True).start()

    def _get_reserved_ports(self) -> set:
        """從設定檔讀取已被其他服務占用的端口，以避免衝突"""
        reserved = {8080}  # 預設排除常見的本地 API 服務端口
        try:
            import yaml
            config_path = self.base_dir / "config.yaml"
            if config_path.exists():
                with open(config_path, 'r', encoding='utf-8') as f:
                    cfg = yaml.safe_load(f) or {}
                translation = cfg.get('translation', {})
                # 解析自訂模型的 base_url
                for model in translation.get('custom_models', []):
                    url = model.get('base_url', '')
                    self._extract_port(url, reserved)
                # 解析 gpt_base_url
                self._extract_port(translation.get('gpt_base_url', ''), reserved)
                # 解析 llama server_url
                llama = translation.get('llama', {})
                self._extract_port(llama.get('server_url', ''), reserved)
        except Exception as e:
            logger.warning(f"讀取設定檔端口時發生錯誤: {e}")
        logger.info(f"保留端口（不使用）: {reserved}")
        return reserved

    def _extract_port(self, url: str, port_set: set):
        """從 URL 字串中解析端口號並加入集合"""
        if not url:
            return
        try:
            from urllib.parse import urlparse
            parsed = urlparse(url)
            if parsed.port:
                port_set.add(parsed.port)
        except (ValueError, TypeError, AttributeError):
            pass

    def _pick_backend_port(self, preferred: int, reserved: set = None) -> int:
        """從首選端口開始依序尋找可用端口，跳過已保留端口"""
        if reserved is None:
            reserved = set()
        # 依序嘗試 preferred ~ preferred+98
        for port in range(preferred, preferred + 99):
            if port in reserved:
                logger.debug(f"端口 {port} 在保留清單中，跳過")
                continue
            if not self._is_port_in_use(port):
                return port
        # 極少數情況下全部被佔用，回傳首選（讓系統報錯）
        logger.error("找不到可用端口，回傳首選端口")
        return preferred

    def _is_port_in_use(self, port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            return s.connect_ex(("127.0.0.1", port)) == 0


def main():
    """主入口"""
    import argparse
    
    parser = argparse.ArgumentParser(description="Stream Translator")
    parser.add_argument(
        '--prod',
        action='store_true',
        help='生產模式（使用構建後的前端）'
    )
    parser.add_argument(
        '--backend',
        action='store_true',
        help='啟動後端服務（內部使用）'
    )
    parser.add_argument(
        '--port',
        type=int,
        default=8010,
        help='後端埠號（內部使用）'
    )
    parser.add_argument(
        '--disable-gpu',
        action='store_true',
        help='WebView 使用完整軟體渲染（顯示仍異常時的退回選項）'
    )
    parser.add_argument(
        '--enable-webview-gpu',
        action='store_true',
        help='WebView 使用完整 GPU 渲染；Windows 預設為 GPU 合成搭配 CPU 光柵化'
    )
    parser.add_argument(
        '--enable-webview-direct-composition',
        action='store_true',
        help='實驗性啟用 Windows DirectComposition，供顯示相容性測試'
    )
    parser.add_argument(
        '--disable-webview-direct-composition',
        action='store_true',
        help='停用 Windows DirectComposition，供顯示相容性測試'
    )
    parser.add_argument("--webview-engine", help="主視窗引擎：webview2 或 qtwebengine")
    args = parser.parse_args()

    if args.backend:
        run_backend_directly(args.port)
        return

    try:
        is_frozen = getattr(sys, 'frozen', False)
        dev_mode = (not args.prod) and (not is_frozen)
        
        # 渲染模式只影響 WebView 介面，不影響 ASR/LLM GPU。命令列參數
        # 優先，其次是 config.yaml 的 ui.webview_rendering。
        from backend.config import settings
        render_mode = resolve_webview_render_mode(
            args, read_configured_webview_render_mode(settings.CONFIG_FILE)
        )
        disable_webview_gpu = apply_webview_render_mode(render_mode, args)

        app = UI2Application(dev_mode=dev_mode, disable_gpu=disable_webview_gpu,
                             webview_engine=resolve_engine(args, read_configured_engine(settings.CONFIG_FILE)))
        exit_code = app.run()
        app.cleanup()
        sys.exit(exit_code)
    except KeyboardInterrupt:
        logger.info("收到中斷信號，正在關閉...")
        sys.exit(0)
    except Exception as e:
        logger.exception(f"應用程式發生錯誤: {e}")
        sys.exit(1)


def run_backend_directly(port: int):
    """在打包模式下直接啟動後端"""
    import uvicorn
    from backend.main import app
    # A windowed PyInstaller executable has no console streams. Uvicorn's
    # default formatter probes sys.stderr.isatty(), which crashes when the
    # packaged app is launched with --backend. Application file logging is
    # configured separately, so disable only uvicorn's console log config.
    uvicorn.run(
        app,
        host=get_admin_host(),
        port=port,
        log_level="info",
        access_log=False,
        log_config=None,
    )


if __name__ == "__main__":
    main()
