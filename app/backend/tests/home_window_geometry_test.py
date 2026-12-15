from PyQt6.QtCore import QPoint, QRect

from windows import clamp_frame_rect, saved_window_state


def test_legacy_maximized_size_fits_work_area_with_title_bar():
    # The legacy client position is used as a frame position on restore.
    # Its 1081-pixel client height plus the 23-pixel title bar fills the work area.
    frame = QRect(0, 23, 2048, 1081 + 23)
    available = QRect(0, 0, 2048, 1104)

    assert clamp_frame_rect(frame, available) == available


def test_oversized_frame_shrinks_and_moves_inside_secondary_work_area():
    available = QRect(-1920, 40, 1920, 1000)
    frame = QRect(-1950, 0, 2100, 1100)

    assert clamp_frame_rect(frame, available) == available


def test_frame_that_fits_moves_without_resizing():
    available = QRect(0, 0, 2048, 1104)
    frame = QRect(1800, 900, 400, 300)

    assert clamp_frame_rect(frame, available) == QRect(1648, 804, 400, 300)


def test_frame_inside_work_area_keeps_its_position_and_size():
    frame = QRect(100, 150, 900, 700)

    assert clamp_frame_rect(frame, QRect(0, 0, 2048, 1104)) == frame


def test_saved_maximized_state_uses_normal_frame_position_and_client_size():
    normal_client = QRect(108, 131, 900, 700)

    assert saved_window_state(normal_client, QPoint(8, 31), True) == {
        "x": 100,
        "y": 100,
        "width": 900,
        "height": 700,
        "maximized": True,
    }


def test_saved_normal_state_accounts_for_title_bar():
    client = QRect(0, 23, 2048, 1081)

    assert saved_window_state(client, QPoint(0, 23), False) == {
        "x": 0,
        "y": 0,
        "width": 2048,
        "height": 1081,
        "maximized": False,
    }
