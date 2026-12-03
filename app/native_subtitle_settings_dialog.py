"""浮動字幕的原生外觀設定視窗。"""

import json
import logging

from PyQt6.QtCore import QSignalBlocker, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QIcon, QPixmap
from PyQt6.QtWidgets import (
    QCheckBox, QColorDialog, QDialog, QFormLayout, QHBoxLayout, QLabel,
    QPushButton, QSlider, QTabWidget, QVBoxLayout, QWidget,
)

logger = logging.getLogger(__name__)


class NativeSubtitleSettingsDialog(QDialog):
    settingsChanged = pyqtSignal(str)

    def __init__(self, config_manager, parent=None):
        super().__init__(
            parent, Qt.WindowType.Window | Qt.WindowType.WindowStaysOnTopHint
        )
        self._config_manager = config_manager
        self._defaults = config_manager.DEFAULT_CONFIG["subtitle_settings"]
        self._settings = {}
        self._dirty_keys: set[str] = set()
        self._loading = False
        self._sliders = {}
        self._checks = {}
        self._colors = {}
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(250)
        self._save_timer.timeout.connect(self._flush_save)
        self.finished.connect(self._flush_save)

        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setWindowTitle("字幕外觀設定")
        self.resize(420, 560)
        self.setStyleSheet("""
            QDialog { background: #0f172a; }
            QLabel, QCheckBox { color: #f1f5f9; }
            QTabWidget::pane {
                background: #1e293b; border: 1px solid #334155; border-radius: 8px;
            }
            QTabBar::tab {
                background: #0f172a; color: #cbd5e1; padding: 10px 16px;
            }
            QTabBar::tab:selected { color: white; border-bottom: 2px solid #3b82f6; }
            QSlider::groove:horizontal { height: 4px; background: #475569; }
            QSlider::sub-page:horizontal { background: #3b82f6; }
            QSlider::handle:horizontal {
                background: #60a5fa; width: 14px; margin: -5px 0; border-radius: 7px;
            }
            QPushButton {
                color: #f1f5f9; background: #334155; border: 1px solid #475569;
                border-radius: 6px; padding: 7px 12px;
            }
            QPushButton:hover, QPushButton:focus, QCheckBox:focus, QSlider:focus {
                border: 1px solid #60a5fa;
            }
            QPushButton#closeButton { background: #2563eb; }
            QPushButton#closeButton:hover { background: #1d4ed8; }
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(14)
        tabs = QTabWidget()
        layout.addWidget(tabs, 1)

        display = self._add_tab(tabs, "字型與顯示")
        self._add_slider(display, "字體大小", "fontSize", 16, 80)
        self._add_slider(display, "字體粗細", "fontWeight", 300, 900, unit=100)
        self._add_slider(display, "最大顯示句數", "maxDisplayCount", 1, 100)
        for key, label in (
            ("showOriginal", "顯示原文"),
            ("showTranslated", "顯示翻譯"),
            ("showTimestamp", "顯示時間戳"),
            ("showLatency", "顯示處理延遲"),
            ("autoScroll", "自動捲動"),
            ("mousePassthrough", "滑鼠穿透"),
        ):
            check = QCheckBox(label)
            check.setObjectName(key)
            check.toggled.connect(lambda checked, key=key: self._change(key, checked))
            self._checks[key] = check
            display.addRow(check)

        colors = self._add_tab(tabs, "色彩與背景")
        self._add_slider(colors, "背景透明度", "backgroundOpacity", 0, 100, suffix="%")
        for key, label in (
            ("textColor", "原文顏色"),
            ("translatedColor", "翻譯顏色"),
            ("backgroundColor", "背景顏色"),
        ):
            button = QPushButton()
            button.setObjectName(key)
            button.setAccessibleName(label)
            button.clicked.connect(lambda _checked, key=key, label=label: self._pick_color(key, label))
            self._colors[key] = button
            colors.addRow(label, button)

        footer = QHBoxLayout()
        reset = QPushButton("重設預設值")
        reset.setObjectName("resetButton")
        reset.clicked.connect(self._reset)
        footer.addWidget(reset)
        footer.addStretch()
        close = QPushButton("關閉")
        close.setObjectName("closeButton")
        close.clicked.connect(self.close)
        footer.addWidget(close)
        layout.addLayout(footer)

        self.reload_from_config()

    @staticmethod
    def _add_tab(tabs, title):
        page = QWidget()
        form = QFormLayout(page)
        form.setContentsMargins(16, 18, 16, 18)
        form.setVerticalSpacing(12)
        tabs.addTab(page, title)
        return form

    def _add_slider(self, form, title, key, minimum, maximum, unit=1, suffix=""):
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setObjectName(key)
        slider.setAccessibleName(title)
        slider.setRange(minimum // unit, maximum // unit)
        slider.setPageStep(1 if unit > 1 else 5)
        value_label = QLabel()
        value_label.setMinimumWidth(38)
        value_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._sliders[key] = slider, value_label, unit, suffix
        slider.valueChanged.connect(lambda value: self._change_slider(key, value))
        row = QHBoxLayout()
        row.addWidget(slider, 1)
        row.addWidget(value_label)
        form.addRow(title, row)

    def _change_slider(self, key, value):
        _, label, unit, suffix = self._sliders[key]
        label.setText(f"{value * unit}{suffix}")
        self._change(key, value * unit)

    def _pick_color(self, key, title):
        color = QColorDialog.getColor(self._get_color(key), self, title)
        if color.isValid():
            self._set_swatch(key, color)
            self._change(key, color.name())

    def _get_color(self, key):
        color = QColor(str(self._settings[key]))
        return color if color.isValid() else QColor(self._defaults[key])

    def _set_swatch(self, key, color):
        swatch = QPixmap(18, 18)
        swatch.fill(color)
        self._colors[key].setIcon(QIcon(swatch))
        self._colors[key].setText(color.name().upper())

    def _sync_controls(self):
        for key, (slider, label, unit, suffix) in self._sliders.items():
            try:
                minimum = slider.minimum() * unit
                maximum = slider.maximum() * unit
                value = round(max(minimum, min(maximum, int(self._settings[key]))) / unit)
            except (TypeError, ValueError, OverflowError):
                value = self._defaults[key] // unit
            with QSignalBlocker(slider):
                slider.setValue(value)
            label.setText(f"{slider.value() * unit}{suffix}")
        for key, check in self._checks.items():
            with QSignalBlocker(check):
                check.setChecked(bool(self._settings[key]))
        for key in self._colors:
            self._set_swatch(key, self._get_color(key))

    def reload_from_config(self):
        saved = self._config_manager.get_config().get("subtitle_settings", {})
        pending = {key: self._settings[key] for key in self._dirty_keys}
        self._settings = {**self._defaults, **saved, **pending}
        self._sync_controls()

    def sync_mouse_passthrough(self, enabled: bool) -> None:
        self._loading = True
        try:
            self._settings["mousePassthrough"] = enabled
            self._checks["mousePassthrough"].setChecked(enabled)
        finally:
            self._loading = False

    def _change(self, key, value):
        if self._loading:
            return
        self._settings[key] = value
        self._publish({key: value})

    def _publish(self, changes):
        self._dirty_keys.update(changes)
        self._save_timer.start()
        self.settingsChanged.emit(json.dumps(changes))

    def _reset(self):
        defaults = {
            key: value for key, value in self._defaults.items() if not key.startswith("_")
        }
        self._settings.update(defaults)
        self._sync_controls()
        self._publish(defaults)

    def _flush_save(self):
        self._save_timer.stop()
        if self._dirty_keys:
            changes = {key: self._settings[key] for key in self._dirty_keys}
            try:
                self._config_manager.update_section("subtitle_settings", changes)
            except Exception:
                logger.exception("儲存字幕外觀設定失敗")
            else:
                self._dirty_keys.clear()

    def closeEvent(self, event):
        self._flush_save()
        super().closeEvent(event)
