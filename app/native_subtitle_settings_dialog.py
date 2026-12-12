"""浮動字幕的原生外觀設定視窗。"""

import json
import logging

from PyQt6.QtCore import QSignalBlocker, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFont
from PyQt6.QtWidgets import (
    QCheckBox, QColorDialog, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel,
    QPushButton, QSizePolicy, QSlider, QTabWidget, QVBoxLayout, QWidget,
)

logger = logging.getLogger(__name__)


class _ToggleCard(QCheckBox):
    def hitButton(self, pos):
        return self.rect().contains(pos)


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
        self._swatches = {}
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(250)
        self._save_timer.timeout.connect(self._flush_save)
        self.finished.connect(self._flush_save)

        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setWindowTitle("字幕外觀設定")
        self.resize(440, 500)
        self.setMinimumSize(400, 460)
        self.setObjectName("subtitleSettings")
        font = QFont()
        font.setFamilies(["Microsoft JhengHei UI", "Segoe UI", "sans-serif"])
        font.setPointSize(10)
        self.setFont(font)
        self.setStyleSheet("""
            QDialog#subtitleSettings { background: #0b1220; }
            QLabel, QCheckBox, QPushButton { color: #f8fafc; }
            QLabel[muted="true"] { color: #94a3b8; }
            QFrame[card="true"], QCheckBox {
                background: #131d31;
                border: 1px solid rgba(255, 255, 255, 23);
                border-radius: 12px;
            }
            QLabel[pill="true"] {
                background: #1e293b; border-radius: 8px; padding: 3px 8px;
                font-family: "Consolas", monospace; font-weight: bold;
            }
            QFrame[swatch="true"] {
                border: 1px solid rgba(255, 255, 255, 46); border-radius: 6px;
            }
            QCheckBox { padding: 6px 10px; spacing: 8px; }
            QCheckBox:hover { background: #1b2942; border-color: #60a5fa; }
            QCheckBox:checked {
                background: rgba(29, 78, 216, 51); border-color: #1d4ed8;
            }
            QCheckBox:checked:hover, QCheckBox:focus { border-color: #60a5fa; }
            QCheckBox::indicator {
                width: 12px; height: 12px;
                border: 1px solid #64748b; border-radius: 4px; background: #0b1220;
            }
            QCheckBox::indicator:checked { background: #3b82f6; border-color: #93c5fd; }
            QTabWidget::pane { border: 0; }
            QTabBar::tab {
                color: #94a3b8; padding: 7px 15px; border-bottom: 2px solid transparent;
            }
            QTabBar::tab:hover { color: #f8fafc; }
            QTabBar::tab:selected { color: #60a5fa; border-bottom-color: #3b82f6; }
            QSlider::groove:horizontal { height: 4px; background: #334155; border-radius: 2px; }
            QSlider::sub-page:horizontal { background: #3b82f6; border-radius: 2px; }
            QSlider::handle:horizontal {
                background: #60a5fa; width: 14px; margin: -5px 0; border-radius: 7px;
            }
            QPushButton {
                background: #1e293b; border: 1px solid #334155;
                border-radius: 8px; padding: 5px 12px;
            }
            QPushButton:hover, QPushButton:focus { border-color: #60a5fa; }
            QSlider::handle:horizontal:hover, QSlider::handle:horizontal:focus {
                background: #bfdbfe;
            }
            QPushButton#closeButton { background: #2563eb; border-color: #3b82f6; }
            QPushButton#closeButton:hover { background: #1d4ed8; }
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)
        layout.addWidget(self._create_preview())
        tabs = QTabWidget()
        layout.addWidget(tabs, 1)

        display = self._add_tab(tabs, "字型與顯示")
        slider_card, sliders = self._card(QGridLayout)
        display.addWidget(slider_card, 1)
        self._add_slider(sliders, "字體大小", "fontSize", 16, 80)
        self._add_slider(sliders, "字體粗細", "fontWeight", 300, 900, unit=100)
        self._add_slider(sliders, "最大顯示句數", "maxDisplayCount", 1, 100)
        toggles = QGridLayout()
        toggles.setSpacing(8)
        toggles.setColumnStretch(0, 1)
        toggles.setColumnStretch(1, 1)
        display.addLayout(toggles, 1)
        for index, (key, label) in enumerate((
            ("showOriginal", "顯示原文"),
            ("showTranslated", "顯示翻譯"),
            ("showTimestamp", "顯示時間戳"),
            ("showLatency", "顯示處理延遲"),
            ("autoScroll", "自動捲動"),
            ("typingEffect", "逐字顯示效果"),
            ("mousePassthrough", "滑鼠穿透"),
        )):
            check = _ToggleCard(label)
            check.setObjectName(key)
            check.toggled.connect(lambda checked, key=key: self._change(key, checked))
            self._checks[key] = check
            check.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            row, column = divmod(index, 2)
            toggles.addWidget(check, row, column)
            toggles.setRowStretch(row, 1)

        colors = self._add_tab(tabs, "色彩與背景")
        opacity_card, opacity = self._card(QGridLayout)
        colors.addWidget(opacity_card)
        self._add_slider(opacity, "背景透明度", "backgroundOpacity", 0, 100, suffix="%")
        color_card, color_rows = self._card(QGridLayout)
        colors.addWidget(color_card, 1)
        for key, label in (
            ("textColor", "原文顏色"),
            ("translatedColor", "翻譯顏色"),
            ("backgroundColor", "背景顏色"),
        ):
            button = QPushButton("選擇顏色")
            button.setObjectName(key)
            button.setAccessibleName(label)
            button.clicked.connect(lambda _checked, key=key, label=label: self._pick_color(key, label))
            self._colors[key] = button
            swatch = QFrame()
            swatch.setProperty("swatch", True)
            swatch.setFixedSize(24, 24)
            hex_label = self._pill()
            self._swatches[key] = swatch, hex_label
            row = QHBoxLayout()
            row.addStretch()
            row.addWidget(swatch)
            row.addWidget(hex_label)
            row.addWidget(button)
            self._add_form_row(color_rows, label, row)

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
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(8)
        tabs.addTab(page, title)
        return layout

    @staticmethod
    def _card(layout_type):
        card = QFrame()
        card.setProperty("card", True)
        layout = layout_type(card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)
        return card, layout

    @staticmethod
    def _pill():
        label = QLabel()
        label.setProperty("pill", True)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        return label

    @staticmethod
    def _add_form_row(form, title, content):
        index = form.rowCount() if form.count() else 0
        label = QLabel(title)
        label.setProperty("muted", True)
        form.addWidget(label, index, 0)
        form.addLayout(content, index, 1)
        form.setColumnStretch(1, 1)
        form.setRowStretch(index, 1)

    def _create_preview(self):
        preview, layout = self._card(QVBoxLayout)
        preview.setObjectName("subtitlePreview")
        preview.setFixedHeight(76)
        layout.setContentsMargins(5, 5, 5, 5)
        self._preview_subtitles = QFrame()
        self._preview_subtitles.setObjectName("previewSubtitles")
        lines = QVBoxLayout(self._preview_subtitles)
        lines.setContentsMargins(6, 0, 6, 0)
        lines.setSpacing(0)
        lines.addStretch()
        self._preview_labels = {}
        for key, sample in (
            ("showOriginal", "おはようございます"),
            ("showTranslated", "早安，歡迎收看直播"),
        ):
            label = QLabel(sample)
            label.setObjectName(f"{key}Preview")
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lines.addWidget(label)
            self._preview_labels[key] = label
        lines.addStretch()
        layout.addWidget(self._preview_subtitles)
        return preview

    def _add_slider(self, form, title, key, minimum, maximum, unit=1, suffix=""):
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setObjectName(key)
        slider.setAccessibleName(title)
        slider.setRange(minimum // unit, maximum // unit)
        slider.setPageStep(1 if unit > 1 else 5)
        value_label = self._pill()
        value_label.setFixedWidth(54)
        self._sliders[key] = slider, value_label, unit, suffix
        slider.valueChanged.connect(lambda value: self._change_slider(key, value))
        row = QHBoxLayout()
        row.addWidget(slider, 1)
        row.addWidget(value_label)
        self._add_form_row(form, title, row)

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
        swatch, hex_label = self._swatches[key]
        swatch.setStyleSheet(f"background-color: {color.name()};")
        hex_label.setText(color.name().upper())

    def _update_preview(self):
        font_size = self._sliders["fontSize"][0].value()
        preview_size = max(13, min(22, round(font_size * 0.55)))
        weight = self._sliders["fontWeight"][0].value() * 100
        opacity = self._sliders["backgroundOpacity"][0].value()
        background = self._get_color("backgroundColor")
        alpha = round(opacity * 255 / 100)
        self._preview_subtitles.setStyleSheet(
            f"QFrame#previewSubtitles {{ border-radius: 8px; background-color: rgba("
            f"{background.red()}, {background.green()}, {background.blue()}, {alpha}); }}"
        )
        for visibility_key, color_key in (
            ("showOriginal", "textColor"),
            ("showTranslated", "translatedColor"),
        ):
            label = self._preview_labels[visibility_key]
            label.setVisible(self._checks[visibility_key].isChecked())
            label.setStyleSheet(
                f"color: {self._get_color(color_key).name()}; "
                f"font-size: {preview_size}px; font-weight: {weight};"
            )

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
        self._update_preview()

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
        if key in (
            "fontSize", "fontWeight", "backgroundOpacity", "showOriginal", "showTranslated",
            "textColor", "translatedColor", "backgroundColor",
        ):
            self._update_preview()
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
