"""不依賴 Chromium 的原生 Qt 浮動字幕視窗。"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable

from PyQt6.QtCore import QDateTime, QEasingCurve, QElapsedTimer, QPoint, QRect, QTimer, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QMouseEvent, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import QApplication, QPushButton, QWidget

from subtitle_history import classify_subtitle_update, entries_fitting_height, find_subtitle_index
from ui_perf import SubtitlePaintMonitor, perf_enabled


logger = logging.getLogger(__name__)

CONTENT_MARGIN = 16
ENTRY_TRAILING_GAP = 6
MIN_WINDOW_HEIGHT = 240
CONTROL_SIZE = 32
CONTROL_STEP = 40
CONTROL_X_INSET = 41
CONTROL_FIRST_Y = CONTROL_STEP


def visible_entries_height(entries: list[dict[str, Any]]) -> int:
    """Height actually painted; the final row has no following-row gap."""
    if not entries:
        return 0
    return max(0, sum(int(entry["height"]) for entry in entries) - ENTRY_TRAILING_GAP)


def subtitle_content_origin(window_height: int, entries: list[dict[str, Any]], overflowed: bool) -> int:
    """Keep a small edge gap and remove leftover space after history starts scrolling."""
    if not overflowed:
        return CONTENT_MARGIN
    total_height = visible_entries_height(entries)
    return max(CONTENT_MARGIN, window_height - CONTENT_MARGIN - total_height)


def entries_filling_viewport(
    entries: list[dict[str, Any]],
    available_height: int,
    minimum_partial_height: int,
) -> tuple[list[dict[str, Any]], bool]:
    """Keep newest complete entries and use spare space for the previous row's top."""
    complete = entries_fitting_height(entries, available_height + ENTRY_TRAILING_GAP)
    overflowed = len(complete) < len(entries)
    if not overflowed:
        return complete, False

    remaining = max(0, available_height - visible_entries_height(complete))
    first_complete_index = len(entries) - len(complete)
    if first_complete_index > 0 and remaining >= minimum_partial_height:
        partial = dict(entries[first_complete_index - 1])
        safe_height = complete_partial_entry_height(partial, remaining)
        if safe_height >= minimum_partial_height:
            partial["partial_height"] = safe_height
            partial["partial_slot_height"] = safe_height
            partial["partial_crop_top"] = max(0, int(partial["height"]) - safe_height)
            return [partial, *complete], True
    return complete, True


def complete_partial_entry_height(entry: dict[str, Any], available_height: int) -> int:
    """Keep the entry tail only when its final text row remains complete.

    The final row is normally the translation.  Cropping from the entry tail
    makes the older original sentence leave through the top edge first, which
    matches the direction of natural upward scrolling.
    """
    rows = entry.get("rows", [])
    if not rows:
        return 0
    final_row_height = int(rows[-1][2]) + 4
    # _paint_entry adds a small trailing gap after the final text row.
    required_tail_height = final_row_height + ENTRY_TRAILING_GAP
    if available_height < required_tail_height:
        return 0
    return min(int(entry.get("height", available_height)), available_height)


class PassthroughButton(QPushButton):
    """Layer control; its blue state means pass-through is on."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self.setFixedSize(CONTROL_SIZE, CONTROL_SIZE)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName("切換字幕滑鼠穿透")

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        active = self.isChecked()
        background = QColor(37, 99, 235, 175) if active else QColor(0, 0, 0, 105)
        if self.underMouse():
            background = background.lighter(135)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(background)
        painter.drawEllipse(0, 0, CONTROL_SIZE, CONTROL_SIZE)
        self._draw_layer_icon(painter, QRect(6, 4, 20, 20))

    @staticmethod
    def _draw_layer_icon(painter: QPainter, rect: QRect) -> None:
        sx, sy = rect.width() / 24, rect.height() / 24
        layers = QPainterPath()
        layers.moveTo(rect.x() + 12 * sx, rect.y() + 3 * sy)
        layers.lineTo(rect.x() + 22 * sx, rect.y() + 9 * sy)
        layers.lineTo(rect.x() + 12 * sx, rect.y() + 15 * sy)
        layers.lineTo(rect.x() + 2 * sx, rect.y() + 9 * sy)
        layers.closeSubpath()
        layers.moveTo(rect.x() + 2 * sx, rect.y() + 14 * sy)
        layers.lineTo(rect.x() + 12 * sx, rect.y() + 20 * sy)
        layers.lineTo(rect.x() + 22 * sx, rect.y() + 14 * sy)
        painter.setPen(QPen(QColor("#FFFFFF"), max(1.4, 2 * sx), Qt.PenStyle.SolidLine,
                            Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(layers)


class SubtitleStatusControl(QWidget):
    """A separate native window stays clickable while subtitles pass input through."""

    def __init__(self, owner: "NativeSubtitleWindow") -> None:
        flags = (Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                 | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus)
        super().__init__(owner, flags)
        self.owner = owner
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFixedSize(40, CONTROL_STEP + CONTROL_SIZE + 4)
        self.button = PassthroughButton(self)
        self.button.move(4, CONTROL_STEP)
        self.button.clicked.connect(owner.toggle_mouse_passthrough)
        self.refresh()

    def refresh(self) -> None:
        passthrough = bool(self.owner.settings.get("mousePassthrough", False))
        self.button.setChecked(passthrough)
        self.button.setToolTip("讓字幕視窗可操作" if passthrough else "滑鼠可點擊字幕後方的視窗")
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QColor(255, 255, 255, 90))
        painter.setBrush(QColor("#22C55E" if self.owner._asr_ready else "#EF4444"))
        painter.drawEllipse(14, 10, 12, 12)


class NativeSubtitleWindow(QWidget):
    """以 QPainter 繪製字幕，避開透明 QWebEngineView 的合成路徑。"""

    mousePassthroughChanged = pyqtSignal(bool)

    def __init__(
        self,
        config_manager=None,
        on_open_settings: Callable[[], None] | None = None,
        on_stop_translation: Callable[[], None] | None = None,
    ):
        super().__init__()
        self.config_manager = config_manager
        self.on_open_settings = on_open_settings
        self.on_stop_translation = on_stop_translation
        self._lines: list[dict[str, Any]] = []
        self._layout_key = None
        self._layout_cache: list[dict[str, Any]] = []
        self._paint_monitor = SubtitlePaintMonitor(self) if perf_enabled() else None
        self._task_id: str | None = None
        self._history_offset = 0
        self._is_recording = False
        self._asr_ready = False
        self._drag_offset: QPoint | None = None
        self._resize_edge = 0
        self._resize_start_global: QPoint | None = None
        self._resize_start_geometry: QRect | None = None
        self._edge_margin = 8
        self._geometry_ready = False
        self._geometry_save_timer = QTimer(self)
        self._geometry_save_timer.setSingleShot(True)
        self._geometry_save_timer.setInterval(250)
        self._geometry_save_timer.timeout.connect(self._save_geometry)
        self._typing_timer = QTimer(self)
        self._typing_timer.setInterval(32)
        self._typing_timer.timeout.connect(self._advance_typing)
        self._flow_timer = QTimer(self)
        self._flow_timer.setInterval(16)
        self._flow_timer.timeout.connect(self._advance_flow_animation)
        self._flow_clock = QElapsedTimer()
        self._flow_duration_ms = 280
        self._flow_active = False
        self._controls_visible = False
        self._controls_hide_timer = QTimer(self)
        self._controls_hide_timer.setSingleShot(True)
        self._controls_hide_timer.setInterval(2500)
        self._controls_hide_timer.timeout.connect(lambda: self._set_controls_visible(False))

        self.settings: dict[str, Any] = {
            "fontSize": 16,
            "fontWeight": 700,
            "showOriginal": True,
            "showTranslated": True,
            "showTimestamp": False,
            "showLatency": False,
            "position": "bottom",
            "autoScroll": True,
            "typingEffect": False,
            "maxDisplayCount": 5,
            "textColor": "#55FFFF",
            "translatedColor": "#FFDD00",
            "timestampColor": "#FF5500",
            "latencyColor": "#AAFF00",
            "backgroundColor": "#FFFFFF",
            "backgroundOpacity": 5,
            "mousePassthrough": False,
        }

        self.setWindowTitle("字幕")
        app = QApplication.instance()
        if app is not None and not app.windowIcon().isNull():
            self.setWindowIcon(app.windowIcon())
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setMouseTracking(True)
        # 舊版可攜包的預設高度只有 200px；在同時顯示時間、延遲、原文與
        # 譯文時，扣除邊距後通常只容得下一筆。提高最小高度可讓沿用舊
        # config.yaml 的打包版也至少保留多筆字幕視口。
        self.setMinimumSize(240, MIN_WINDOW_HEIGHT)

        self._load_config()
        self._apply_mouse_passthrough()
        self._status_control = SubtitleStatusControl(self)
        self._geometry_ready = True

    def _load_config(self) -> None:
        config = self.config_manager.get_config() if self.config_manager else {}
        self.settings.update(config.get("subtitle_settings", {}))
        geometry = config.get("ui", {}).get("windows", {}).get("floating_subtitle", {})
        self.resize(int(geometry.get("width", 800)), int(geometry.get("height", 300)))
        if isinstance(geometry.get("x"), (int, float)) and isinstance(geometry.get("y"), (int, float)):
            self.move(int(geometry["x"]), int(geometry["y"]))
        else:
            screen = QApplication.primaryScreen()
            if screen is not None:
                area = screen.availableGeometry()
                margin = min(80, max(24, area.height() // 12))
                self.move(area.x() + (area.width() - self.width()) // 2,
                          area.y() + max(0, area.height() - self.height() - margin))

    def _apply_mouse_passthrough(self) -> None:
        enabled = bool(self.settings.get("mousePassthrough", False))
        if bool(self.windowFlags() & Qt.WindowType.WindowTransparentForInput) == enabled:
            return
        was_visible = self.isVisible()
        self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, enabled)
        if was_visible:
            self.show()

    def toggle_mouse_passthrough(self) -> None:
        enabled = not bool(self.settings.get("mousePassthrough", False))
        self.settings["mousePassthrough"] = enabled
        self._apply_mouse_passthrough()
        self._status_control.refresh()
        if self.config_manager:
            self.config_manager.update_section("subtitle_settings", {"mousePassthrough": enabled})
        self.mousePassthroughChanged.emit(enabled)
        if not enabled:
            self._show_controls_temporarily()

    def _sync_status_control(self) -> None:
        if not hasattr(self, "_status_control"):
            return
        if not self.isVisible():
            self._status_control.hide()
            return
        self._status_control.move(self.x() + self.width() - self._status_control.width() - 5,
                                  self.y())
        self._status_control.show()
        self._status_control.raise_()

    def update_subtitle_json(self, payload: str) -> None:
        try:
            data = json.loads(payload)
        except (TypeError, json.JSONDecodeError):
            logger.warning("原生字幕收到無效 JSON")
            return
        if not isinstance(data, dict):
            logger.warning("原生字幕收到非物件 JSON")
            return
        index = find_subtitle_index(self._lines, data)
        previous = self._lines[index] if index >= 0 else None
        action = classify_subtitle_update(previous, data)
        if action == "ignore":
            return
        if action == "remove":
            self._lines.pop(index)
            self._history_offset = min(self._history_offset, self._max_history_offset())
            if not self._has_pending_typing():
                self._typing_timer.stop()
            self.update()
            return
        if action == "update" and previous is not None:
            data["_received_at_ms"] = previous.get(
                "_received_at_ms", QDateTime.currentMSecsSinceEpoch()
            )
            if "state" not in data and "state" in previous:
                data["state"] = previous["state"]
            if "revision" not in data and "revision" in previous:
                data["revision"] = previous["revision"]
            if "session_id" not in data and "session_id" in previous:
                data["session_id"] = previous["session_id"]
            data["_display_original"] = self._reconcile_display(
                str(previous.get("_display_original", "")), str(data.get("original", ""))
            )
            data["_display_translated"] = self._reconcile_display(
                str(previous.get("_display_translated", "")), str(data.get("translated", ""))
            )
            self._lines[index] = data
        else:
            data["_received_at_ms"] = QDateTime.currentMSecsSinceEpoch()
            data["_display_original"] = ""
            data["_display_translated"] = ""
            self._lines.append(data)
            self._start_flow_animation()
        history_limit = max(100, int(self.settings.get("maxDisplayCount", 5)) * 3)
        self._lines = self._lines[-history_limit:]
        if self.settings.get("autoScroll", True):
            self._history_offset = 0
        if not self.settings.get("typingEffect", False):
            data["_display_original"] = str(data.get("original", ""))
            data["_display_translated"] = str(data.get("translated", ""))
        elif self._has_pending_typing():
            self._typing_timer.start()
        self.update()

    def _start_flow_animation(self) -> None:
        """Animate only when a distinct subtitle row enters the viewport."""
        self._flow_active = True
        self._flow_clock.restart()
        self._flow_timer.start()

    def _flow_progress(self) -> float:
        if not self._flow_active or not self._flow_clock.isValid():
            return 1.0
        linear = min(1.0, self._flow_clock.elapsed() / self._flow_duration_ms)
        return float(QEasingCurve(QEasingCurve.Type.OutCubic).valueForProgress(linear))

    def _advance_flow_animation(self) -> None:
        if self._flow_progress() >= 1.0:
            self._flow_active = False
            self._flow_timer.stop()
        self.update()

    def clear_subtitles(self) -> None:
        self._task_id = None
        self._typing_timer.stop()
        self._flow_timer.stop()
        self._flow_active = False
        self._lines.clear()
        self._history_offset = 0
        self.update()

    def begin_task(self, task_id: str) -> None:
        """Clear history only when translation switches to a genuinely new task."""
        task_id = str(task_id)
        if self._task_id == task_id:
            return
        self._task_id = task_id
        self._typing_timer.stop()
        self._flow_timer.stop()
        self._flow_active = False
        self._lines.clear()
        self._history_offset = 0
        self.update()

    @staticmethod
    def _reconcile_display(rendered: str, target: str) -> str:
        """保留仍相同的前綴，避免串流內容修訂時整句閃爍。"""
        prefix_length = 0
        for old_char, new_char in zip(rendered, target):
            if old_char != new_char:
                break
            prefix_length += 1
        return target[:prefix_length]

    def _has_pending_typing(self) -> bool:
        return any(
            str(line.get(f"_display_{field}", "")) != str(line.get(field, ""))
            for line in self._lines
            for field in ("original", "translated")
        )

    def _advance_typing(self) -> None:
        changed = False
        for line in self._lines:
            for field in ("original", "translated"):
                target = str(line.get(field, ""))
                display_key = f"_display_{field}"
                rendered = str(line.get(display_key, ""))
                if len(rendered) < len(target):
                    # 長句每格多顯示一些字，仍保有清楚的流動感且不拖慢字幕。
                    step = max(1, (len(target) + 89) // 90)
                    line[display_key] = target[:len(rendered) + step]
                    changed = True
        if changed:
            self.update()
        if not self._has_pending_typing():
            self._typing_timer.stop()

    def update_settings_json(self, payload: str) -> None:
        try:
            self.settings.update(json.loads(payload))
            if not self.settings.get("typingEffect", False):
                self._typing_timer.stop()
                for line in self._lines:
                    for field in ("original", "translated"):
                        line[f"_display_{field}"] = str(line.get(field, ""))
            self._apply_mouse_passthrough()
            self._status_control.refresh()
            self._history_offset = min(self._history_offset, self._max_history_offset())
            self.update()
        except (TypeError, ValueError, json.JSONDecodeError):
            logger.warning("原生字幕收到無效設定 JSON")

    def update_recording_state(self, is_recording: bool) -> None:
        self._is_recording = bool(is_recording)
        self.update()

    def update_asr_ready(self, ready: bool) -> None:
        self._asr_ready = bool(ready)
        self._status_control.refresh()
        self.update()

    def paintEvent(self, event) -> None:
        monitor = self._paint_monitor
        if monitor is None:
            self._paint_subtitles()
            return
        clock = QElapsedTimer()
        clock.start()
        self._paint_subtitles()
        monitor.record(clock.nsecsElapsed())

    def _paint_subtitles(self) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)

        opacity = max(0, min(100, int(self.settings.get("backgroundOpacity", 5))))
        background = QColor(str(self.settings.get("backgroundColor", "#FFFFFF")))
        background.setAlpha(round(opacity * 2.55))
        path = QPainterPath()
        path.addRoundedRect(0, 0, self.width(), self.height(), 14, 14)
        painter.fillPath(path, background)

        font_size = max(10, int(self.settings.get("fontSize", 16)))
        font_weight = max(100, min(900, int(self.settings.get("fontWeight", 700))))
        text_font = QFont("Microsoft JhengHei UI")
        text_font.setPixelSize(font_size)
        text_font.setWeight(QFont.Weight(font_weight))
        metadata_font = QFont(text_font)
        metadata_font.setPixelSize(max(10, round(font_size * 0.48)))

        margin = CONTENT_MARGIN
        content_width = max(80, self.width() - margin * 2 - 42)
        all_entries = self._layout_entries(text_font, metadata_font, content_width)
        # entry.height 已包含每筆尾端間距；分隔線畫在該間距內，不可再次
        # 累加，否則會誤判溢出並造成頂部裁切、底部留白過多。
        available_height = max(0, self.height() - margin * 2)
        # Each entry reserves a following-row gap. Give the final entry that
        # gap while fitting, then remove it from the visible edge calculation.
        minimum_partial_height = metadata_font.pixelSize() + max(10, text_font.pixelSize() // 2) + 4
        entries, overflowed = entries_filling_viewport(
            all_entries,
            available_height,
            minimum_partial_height,
        )
        has_partial_entry = bool(entries and entries[0].get("partial_height"))
        # 尚未填滿時由頂端的小間隙開始；開始淘汰舊字幕後，最新內容貼住
        # 底部的小間隙，避免第三筆進來時在下方留下大片空白。
        y = margin if has_partial_entry else subtitle_content_origin(self.height(), entries, overflowed)

        flow_progress = self._flow_progress()
        flow_offset = 0
        outgoing_entry = None
        if self._flow_active and entries and overflowed:
            # At progress 0 the existing rows retain their old positions. The
            # incoming row starts below the content edge; all rows then travel
            # together while the preceding row fades through the top edge.
            flow_offset = round(entries[-1]["height"] * (1.0 - flow_progress))
            first_line_index = entries[0].get("line_index", 0)
            if not has_partial_entry and first_line_index > 0:
                outgoing_entry = self._layout_line(
                    self._lines[first_line_index - 1],
                    text_font,
                    metadata_font,
                    content_width,
                    first_line_index - 1,
                )

        painter.save()
        painter.setClipRect(QRect(margin, margin, self.width() - margin * 2, available_height))
        y += flow_offset
        if outgoing_entry is not None:
            painter.save()
            painter.setOpacity(max(0.0, 1.0 - flow_progress))
            self._paint_entry(painter, outgoing_entry, y - outgoing_entry["height"], margin, content_width, text_font, metadata_font, False)
            painter.restore()

        for index, entry in enumerate(entries):
            partial_height = int(entry.get("partial_height", 0))
            if partial_height > 0:
                crop_top = int(entry.get("partial_crop_top", 0))
                painter.save()
                painter.setClipRect(QRect(margin, y, content_width, partial_height))
                self._paint_entry(
                    painter,
                    entry,
                    y - crop_top,
                    margin,
                    content_width,
                    text_font,
                    metadata_font,
                    False,
                )
                painter.restore()
                y += int(entry.get("partial_slot_height", partial_height))
                continue
            if self._flow_active and index == len(entries) - 1:
                painter.save()
                painter.setOpacity(max(0.15, flow_progress))
                y = self._paint_entry(painter, entry, y, margin, content_width, text_font, metadata_font, index > 0)
                painter.restore()
            else:
                y = self._paint_entry(painter, entry, y, margin, content_width, text_font, metadata_font, index > 0)

        painter.restore()

        self._paint_controls(painter)

    def _paint_entry(self, painter: QPainter, entry: dict[str, Any], y: int, margin: int, content_width: int, text_font: QFont, metadata_font: QFont, separator: bool) -> int:
        if separator:
            painter.setPen(QColor(255, 255, 255, 28))
            painter.drawLine(margin, y - 5, self.width() - margin, y - 5)
        is_provisional = bool(entry.get("is_provisional"))
        if is_provisional:
            painter.save()
            painter.setOpacity(painter.opacity() * 0.72)
        metadata = entry["metadata"]
        badge_width = int(entry.get("provisional_badge_width", 0))
        if metadata or is_provisional:
            painter.setFont(metadata_font)
            timestamp = entry["metadata_timestamp"]
            latency = entry["metadata_latency"]
            metadata_x = margin
            metadata_height = entry["metadata_height"]
            if is_provisional and badge_width > 0:
                badge_rect = QRect(metadata_x, y, badge_width, metadata_height)
                badge_path = QPainterPath()
                badge_path.addRoundedRect(
                    float(badge_rect.x()),
                    float(badge_rect.y()),
                    float(badge_rect.width()),
                    float(badge_rect.height()),
                    4.0,
                    4.0,
                )
                painter.fillPath(badge_path, QColor(245, 158, 11, 72))
                painter.setPen(QColor(251, 191, 36, 170))
                painter.drawPath(badge_path)
                painter.setPen(QColor("#FDE68A"))
                painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, "暫")
                metadata_x += badge_width + 6
            if timestamp:
                timestamp_width = entry["metadata_timestamp_width"]
                painter.setPen(QColor(str(self.settings.get("timestampColor", "#FF5500"))))
                painter.drawText(
                    QRect(metadata_x, y, timestamp_width, metadata_height),
                    Qt.TextFlag.TextWordWrap,
                    timestamp,
                )
                metadata_x += timestamp_width
            if latency:
                latency_text = f" · {latency}" if timestamp else latency
                painter.setPen(QColor(str(self.settings.get("latencyColor", "#AAFF00"))))
                painter.drawText(
                    QRect(metadata_x, y, max(1, content_width - (metadata_x - margin)), metadata_height),
                    Qt.TextFlag.TextWordWrap,
                    latency_text,
                )
            y += metadata_height + 4
        row_font = QFont(text_font)
        if is_provisional:
            row_font.setItalic(True)
        for text, color, height in entry["rows"]:
            painter.fillRect(QRect(margin, y + 2, 4, max(8, height - 4)), color)
            text_rect = QRect(margin + 10, y, content_width - 10, height)
            painter.setFont(row_font)
            painter.setPen(QColor(0, 0, 0, 220))
            painter.drawText(text_rect.translated(2, 2), Qt.TextFlag.TextWordWrap, text)
            painter.setPen(color)
            painter.drawText(text_rect, Qt.TextFlag.TextWordWrap, text)
            y += height + 4
        if is_provisional:
            painter.restore()
        return y + 6

    def _layout_line(self, line: dict[str, Any], text_font: QFont, metadata_font: QFont, width: int, line_index: int) -> dict[str, Any]:
        is_provisional = line.get("state") == "provisional"
        row_font = QFont(text_font)
        if is_provisional:
            row_font.setItalic(True)
        text_metrics = QFontMetrics(row_font)
        metadata_metrics = QFontMetrics(metadata_font)
        metadata_timestamp, metadata_latency = self._metadata_parts(line)
        metadata = " · ".join(part for part in (metadata_timestamp, metadata_latency) if part)
        provisional_badge_width = (metadata_metrics.horizontalAdvance("暫") + 10) if is_provisional else 0
        metadata_timestamp_width = 0
        metadata_height = 0
        if metadata or is_provisional:
            badge_offset = (provisional_badge_width + 6) if provisional_badge_width else 0
            remaining_width = max(1, width - badge_offset)
            if metadata_timestamp:
                metadata_timestamp_width = min(remaining_width, metadata_metrics.horizontalAdvance(metadata_timestamp) + 2)
            latency_text = f" · {metadata_latency}" if metadata_timestamp and metadata_latency else metadata_latency
            latency_width = max(1, remaining_width - metadata_timestamp_width)
            metadata_height = max(
                metadata_metrics.height() if (metadata_timestamp or is_provisional) else 0,
                metadata_metrics.boundingRect(
                    QRect(0, 0, latency_width, 1000), Qt.TextFlag.TextWordWrap, latency_text
                ).height() if latency_text else 0,
            )
        rows: list[tuple[str, QColor, int]] = []
        if self.settings.get("showOriginal", True) and line.get("original"):
            text = str(line.get("_display_original", line["original"]))
            height = max(text_metrics.height(), text_metrics.boundingRect(QRect(0, 0, width - 10, 4000), Qt.TextFlag.TextWordWrap, text).height())
            rows.append((text, QColor(str(self.settings.get("textColor", "#55FFFF"))), height))
        if self.settings.get("showTranslated", True) and line.get("translated"):
            text = str(line.get("_display_translated", line["translated"]))
            height = max(text_metrics.height(), text_metrics.boundingRect(QRect(0, 0, width - 10, 4000), Qt.TextFlag.TextWordWrap, text).height())
            rows.append((text, QColor(str(self.settings.get("translatedColor", "#FFDD00"))), height))
        has_header = bool(metadata or is_provisional)
        return {
            "is_provisional": is_provisional,
            "provisional_badge_width": provisional_badge_width,
            "metadata": metadata,
            "metadata_timestamp": metadata_timestamp,
            "metadata_timestamp_width": metadata_timestamp_width,
            "metadata_latency": metadata_latency,
            "metadata_height": metadata_height,
            "rows": rows,
            "height": metadata_height + (4 if has_header else 0) + sum(row[2] + 4 for row in rows) + ENTRY_TRAILING_GAP,
            "line_index": line_index,
        }

    def _layout_entries(self, text_font: QFont, metadata_font: QFont, width: int) -> list[dict[str, Any]]:
        limit = max(1, int(self.settings.get("maxDisplayCount", 5)))
        end = max(0, len(self._lines) - self._history_offset)
        start = max(0, end - limit)
        lines = self._lines[start:end]
        # Typing updates the display text in place, so snapshot each visible row.
        key = (
            QFont(text_font), QFont(metadata_font), width, self.size(), self.devicePixelRatioF(), start,
            tuple(self.settings.get(name) for name in (
                "showTimestamp", "showLatency", "showOriginal", "showTranslated",
                "textColor", "translatedColor",
            )),
            [line.copy() for line in lines],
        )
        if key != self._layout_key:
            self._layout_cache = [
                self._layout_line(line, text_font, metadata_font, width, line_index)
                for line_index, line in enumerate(lines, start=start)
            ]
            self._layout_key = key
        return self._layout_cache

    def _metadata_text(self, line: dict[str, Any]) -> str:
        timestamp, latency = self._metadata_parts(line)
        return " · ".join(part for part in (timestamp, latency) if part)

    def _metadata_parts(self, line: dict[str, Any]) -> tuple[str, str]:
        timestamp = ""
        if self.settings.get("showTimestamp", False):
            received_at = line.get("_received_at_ms")
            if isinstance(received_at, (int, float)):
                timestamp = QDateTime.fromMSecsSinceEpoch(int(received_at)).toString("HH:mm")
        latency_parts: list[str] = []
        if self.settings.get("showLatency", False):
            latency_fields = (
                ("ASR", "asr_latency_ms"),
                ("排隊", "translation_queue_latency_ms"),
                ("翻譯", "llm_latency_ms"),
                ("總計", "total_latency_ms"),
            )
            for label, field in latency_fields:
                value = line.get(field)
                if isinstance(value, (int, float)):
                    formatted = f"{value / 1000:.2f}s" if value >= 1000 else f"{round(value)}ms"
                    retry = line.get("translation_retry_ms")
                    if field == "llm_latency_ms" and isinstance(retry, (int, float)) and retry > 0:
                        retry_formatted = f"{retry / 1000:.2f}s" if retry >= 1000 else f"{round(retry)}ms"
                        formatted += f"（含重翻 {retry_formatted}）"
                    latency_parts.append(f"{label} {formatted}")
        return timestamp, " · ".join(latency_parts)

    def _paint_controls(self, painter: QPainter) -> None:
        if not self._controls_visible:
            return
        painter.setPen(QColor(255, 255, 255, 185))
        control_font = QFont("Segoe UI Symbol")
        control_font.setPixelSize(18)
        painter.setFont(control_font)
        for name, symbol in self._visible_controls():
            rect = self._named_control_rect(name)
            painter.setBrush(QColor(0, 0, 0, 105))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(rect)
            painter.setPen(QColor(255, 255, 255, 205))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, symbol)

    def _visible_controls(self):
        has_stop = self.on_stop_translation is not None
        if getattr(self, "_controls_have_stop", None) != has_stop:
            self._controls_have_stop = has_stop
            self._control_items = [("settings", "\u2699")]
            if has_stop:
                self._control_items.append(("stop", "\u25a0"))
            self._control_items.extend([("clear", "\u232b"), ("close", "\u00d7")])
        return self._control_items

    def _named_control_rect(self, name: str) -> QRect:
        for index, (control, _) in enumerate(self._visible_controls(), start=1):
            if control == name:
                return self._control_rect(index)
        return QRect()

    def _settings_rect(self) -> QRect:
        return self._named_control_rect("settings")

    def _close_rect(self) -> QRect:
        return self._named_control_rect("close")

    def _stop_rect(self) -> QRect:
        return self._named_control_rect("stop")

    def _clear_rect(self) -> QRect:
        return self._named_control_rect("clear")

    def _control_rect(self, index: int) -> QRect:
        return QRect(self.width() - CONTROL_X_INSET,
                     CONTROL_FIRST_Y + CONTROL_STEP * index,
                     CONTROL_SIZE, CONTROL_SIZE)

    def _set_controls_visible(self, visible: bool) -> None:
        visible = bool(visible)
        if self._controls_visible == visible:
            return
        self._controls_visible = visible
        self.update()

    def _show_controls_temporarily(self) -> None:
        self._set_controls_visible(True)
        self._controls_hide_timer.start()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            local_pos = event.position().toPoint()
            if self._controls_visible and self._settings_rect().contains(local_pos):
                if callable(self.on_open_settings):
                    self.on_open_settings()
                event.accept()
                return
            if self._controls_visible and self._close_rect().contains(local_pos):
                self.close()
                event.accept()
                return
            if self.on_stop_translation is not None and self._controls_visible and self._stop_rect().contains(local_pos):
                if callable(self.on_stop_translation):
                    self.on_stop_translation()
                event.accept()
                return
            if self._controls_visible and self._clear_rect().contains(local_pos):
                self._typing_timer.stop()
                self._flow_timer.stop()
                self._flow_active = False
                self._lines.clear()
                self._history_offset = 0
                self.update()
                event.accept()
                return
            edge = self._edge_at(local_pos)
            if edge:
                self._resize_edge = edge
                self._resize_start_global = event.globalPosition().toPoint()
                self._resize_start_geometry = self.geometry()
                event.accept()
                return
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        self._show_controls_temporarily()
        if self._resize_edge and self._resize_start_global is not None and self._resize_start_geometry is not None:
            self._resize_to(event.globalPosition().toPoint())
            event.accept()
            return
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        self._update_resize_cursor(self._edge_at(event.position().toPoint()))
        super().mouseMoveEvent(event)

    def enterEvent(self, event) -> None:
        self._show_controls_temporarily()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        if not self._resize_edge and self._drag_offset is None:
            self._controls_hide_timer.stop()
            self._set_controls_visible(False)
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._drag_offset = None
        self._resize_edge = 0
        self._resize_start_global = None
        self._resize_start_geometry = None
        self.unsetCursor()
        self._schedule_geometry_save()
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if callable(self.on_open_settings):
            self.on_open_settings()
        event.accept()

    def wheelEvent(self, event) -> None:
        if not self._lines:
            return
        step = 1 if event.angleDelta().y() > 0 else -1
        self._history_offset = max(0, min(self._max_history_offset(), self._history_offset + step))
        self.update()
        event.accept()

    def _max_history_offset(self) -> int:
        limit = max(1, int(self.settings.get("maxDisplayCount", 5)))
        return max(0, len(self._lines) - limit)

    def _edge_at(self, point: QPoint) -> int:
        edge = 0
        if point.x() <= self._edge_margin:
            edge |= 1
        elif point.x() >= self.width() - self._edge_margin:
            edge |= 2
        if point.y() <= self._edge_margin:
            edge |= 4
        elif point.y() >= self.height() - self._edge_margin:
            edge |= 8
        return edge

    def _update_resize_cursor(self, edge: int) -> None:
        cursors = {
            1: Qt.CursorShape.SizeHorCursor,
            2: Qt.CursorShape.SizeHorCursor,
            4: Qt.CursorShape.SizeVerCursor,
            8: Qt.CursorShape.SizeVerCursor,
            5: Qt.CursorShape.SizeFDiagCursor,
            10: Qt.CursorShape.SizeFDiagCursor,
            6: Qt.CursorShape.SizeBDiagCursor,
            9: Qt.CursorShape.SizeBDiagCursor,
        }
        cursor = cursors.get(edge, Qt.CursorShape.ArrowCursor)
        if self.cursor().shape() != cursor:
            self.setCursor(cursor)

    def _resize_to(self, global_pos: QPoint) -> None:
        assert self._resize_start_global is not None
        assert self._resize_start_geometry is not None
        delta = global_pos - self._resize_start_global
        rect = QRect(self._resize_start_geometry)
        if self._resize_edge & 1:
            rect.setLeft(min(rect.right() - self.minimumWidth(), rect.left() + delta.x()))
        if self._resize_edge & 2:
            rect.setRight(max(rect.left() + self.minimumWidth(), rect.right() + delta.x()))
        if self._resize_edge & 4:
            rect.setTop(min(rect.bottom() - self.minimumHeight(), rect.top() + delta.y()))
        if self._resize_edge & 8:
            rect.setBottom(max(rect.top() + self.minimumHeight(), rect.bottom() + delta.y()))
        self.setGeometry(rect)

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self._sync_status_control()
        self._schedule_geometry_save()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_status_control()
        self._schedule_geometry_save()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_status_control()

    def hideEvent(self, event) -> None:
        self._status_control.hide()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        self._status_control.close()
        super().closeEvent(event)

    def _schedule_geometry_save(self) -> None:
        if self._geometry_ready and self.config_manager:
            self._geometry_save_timer.start()

    def _save_geometry(self) -> None:
        if not self.config_manager:
            return
        geometry = self.geometry()
        self.config_manager.save_window_state("floating_subtitle", {
            "x": geometry.x(),
            "y": geometry.y(),
            "width": geometry.width(),
            "height": geometry.height(),
        })
