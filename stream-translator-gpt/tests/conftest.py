import sys

import pytest

from stream_translator_gpt import common


@pytest.fixture(autouse=True)
def _restore_engine_stdio():
    """configure_utf8_stdio() swaps process-wide streams; undo it after each test."""
    saved = (sys.stdout, sys.stderr, common._event_stdout)
    yield
    sys.stdout, sys.stderr, common._event_stdout = saved
