"""Validation shared by desktop and standalone subtitle streams."""


def parse_subtitle_cursor(value):
    if isinstance(value, str) and len(value) <= 20 and value.isascii() and value.isdigit():
        return int(value)
    return None
