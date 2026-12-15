import json
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

QtTest = pytest.importorskip("PyQt6.QtTest", exc_type=ImportError)
QtWidgets = pytest.importorskip("PyQt6.QtWidgets", exc_type=ImportError)

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QPalette

from backend.core.config_manager import ConfigManager
from native_subtitle_settings_dialog import NativeSubtitleSettingsDialog


@pytest.fixture(scope="module")
def qt_app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture
def config_manager(tmp_path):
    return ConfigManager(tmp_path / "config.yaml")


@pytest.fixture
def dialog(qt_app, config_manager):
    window = NativeSubtitleSettingsDialog(config_manager)
    yield window
    window.close()


def test_loads_initial_settings_without_emitting(qt_app, config_manager, monkeypatch):
    config_manager.update_section(
        "subtitle_settings",
        {"fontSize": 36, "fontWeight": 800, "backgroundOpacity": 62, "showOriginal": False},
    )
    initial_signals = []
    reload_from_config = NativeSubtitleSettingsDialog.reload_from_config

    def observe_initial_reload(window):
        spy = QtTest.QSignalSpy(window.settingsChanged)
        reload_from_config(window)
        initial_signals.extend(spy)

    monkeypatch.setattr(NativeSubtitleSettingsDialog, "reload_from_config", observe_initial_reload)
    window = NativeSubtitleSettingsDialog(config_manager)
    assert window.findChild(QtWidgets.QSlider, "fontSize").value() == 36
    assert window.findChild(QtWidgets.QSlider, "fontWeight").value() == 8
    assert window.findChild(QtWidgets.QSlider, "backgroundOpacity").value() == 62
    assert not window.findChild(QtWidgets.QCheckBox, "showOriginal").isChecked()
    assert initial_signals == []
    window.close()


def test_changes_emit_immediately_and_close_flushes(dialog, config_manager):
    spy = QtTest.QSignalSpy(dialog.settingsChanged)
    dialog.findChild(QtWidgets.QSlider, "fontSize").setValue(42)
    assert len(spy) == 1
    assert json.loads(spy[0][0]) == {"fontSize": 42}
    dialog.findChild(QtWidgets.QSlider, "backgroundOpacity").setValue(70)
    assert len(spy) == 2
    assert json.loads(spy[1][0])["backgroundOpacity"] == 70
    dialog.findChild(QtWidgets.QCheckBox, "showOriginal").setChecked(False)
    assert len(spy) == 3
    assert json.loads(spy[2][0])["showOriginal"] is False
    assert config_manager.get_config()["subtitle_settings"]["fontSize"] != 42

    dialog.close()
    saved = ConfigManager(config_manager.config_path).get_config()["subtitle_settings"]
    assert saved["fontSize"] == 42
    assert saved["backgroundOpacity"] == 70
    assert saved["showOriginal"] is False


def test_typing_effect_checkbox_defaults_off_and_persists_on(dialog, config_manager):
    spy = QtTest.QSignalSpy(dialog.settingsChanged)
    checkbox = dialog.findChild(QtWidgets.QCheckBox, "typingEffect")
    assert checkbox.text() == "逐字顯示效果"
    assert not checkbox.isChecked()

    checkbox.setChecked(True)
    assert len(spy) == 1
    assert json.loads(spy[0][0]) == {"typingEffect": True}

    dialog.close()
    saved = ConfigManager(config_manager.config_path).get_config()["subtitle_settings"]
    assert saved["typingEffect"] is True

    dialog.reload_from_config()
    assert checkbox.isChecked()
    assert len(spy) == 1


def test_reset_emits_defaults_and_persists_after_debounce(dialog, config_manager):
    config_manager.update_section(
        "subtitle_settings", {"fontSize": 48, "backgroundOpacity": 80, "showOriginal": False}
    )
    dialog.reload_from_config()
    spy = QtTest.QSignalSpy(dialog.settingsChanged)
    dialog.findChild(QtWidgets.QPushButton, "resetButton").click()

    assert len(spy) == 1
    defaults = ConfigManager.DEFAULT_CONFIG["subtitle_settings"]
    payload = json.loads(spy[0][0])
    keys = ("fontSize", "backgroundOpacity", "showOriginal")
    for key in keys:
        assert payload[key] == defaults[key]

    QtTest.QTest.qWait(400)
    saved = ConfigManager(config_manager.config_path).get_config()["subtitle_settings"]
    for key in keys:
        assert saved[key] == defaults[key]


def test_reload_syncs_overlay_change_without_emitting(dialog, config_manager):
    spy = QtTest.QSignalSpy(dialog.settingsChanged)
    overlay_manager = ConfigManager(config_manager.config_path)
    overlay_manager.update_section("subtitle_settings", {"mousePassthrough": True})

    dialog.reload_from_config()

    assert dialog.findChild(QtWidgets.QCheckBox, "mousePassthrough").isChecked()
    assert len(spy) == 0


def test_font_size_save_preserves_external_passthrough_change(dialog, config_manager):
    spy = QtTest.QSignalSpy(dialog.settingsChanged)
    dialog.findChild(QtWidgets.QSlider, "fontSize").setValue(42)
    assert len(spy) == 1
    assert json.loads(spy[0][0]) == {"fontSize": 42}

    overlay_manager = ConfigManager(config_manager.config_path)
    overlay_manager.update_section("subtitle_settings", {"mousePassthrough": True})
    QtTest.QTest.qWait(400)

    saved = ConfigManager(config_manager.config_path).get_config()["subtitle_settings"]
    assert saved["fontSize"] == 42
    assert saved["mousePassthrough"] is True


def test_sync_mouse_passthrough_updates_checkbox_without_emitting(dialog, config_manager):
    spy = QtTest.QSignalSpy(dialog.settingsChanged)
    checkbox = dialog.findChild(QtWidgets.QCheckBox, "mousePassthrough")
    assert not checkbox.isChecked()

    dialog.sync_mouse_passthrough(True)

    assert checkbox.isChecked()
    assert len(spy) == 0
    dialog.close()
    saved = ConfigManager(config_manager.config_path).get_config()["subtitle_settings"]
    assert saved["mousePassthrough"] is False


def test_dialog_does_not_quit_application_on_close(dialog):
    assert not dialog.testAttribute(Qt.WidgetAttribute.WA_QuitOnClose)


def test_preview_updates_with_visibility_and_text_color(dialog, monkeypatch):
    dialog.show()
    preview = dialog.findChild(QtWidgets.QFrame, "subtitlePreview")
    original = preview.findChild(QtWidgets.QLabel, "showOriginalPreview")
    translated = preview.findChild(QtWidgets.QLabel, "showTranslatedPreview")
    show_original = dialog.findChild(QtWidgets.QCheckBox, "showOriginal")
    show_translated = dialog.findChild(QtWidgets.QCheckBox, "showTranslated")
    assert original.isVisible()
    assert translated.isVisible()

    show_original.setChecked(False)
    assert not original.isVisible()
    assert translated.isVisible()
    show_translated.setChecked(False)
    assert not translated.isVisible()
    show_original.setChecked(True)
    assert original.isVisible()
    assert not translated.isVisible()

    color = QColor("#12ab34")
    monkeypatch.setattr(QtWidgets.QColorDialog, "getColor", lambda *_args: color)
    dialog.findChild(QtWidgets.QPushButton, "textColor").click()
    assert original.palette().color(QPalette.ColorRole.WindowText) == color
