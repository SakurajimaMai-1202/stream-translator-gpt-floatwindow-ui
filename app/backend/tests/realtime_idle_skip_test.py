from __future__ import annotations

import argparse
from pathlib import Path
import sys
import tempfile
import unittest

APP_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = APP_DIR.parent
ENGINE_DIR = REPO_ROOT / "stream-translator-gpt"
for path in (APP_DIR, ENGINE_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from backend.core.config_manager import ConfigManager  # noqa: E402
from stream_translator_gpt.main import _add_audio_arguments  # noqa: E402
from stream_translator_gpt.pipeline_runner import create_subtitle_segmenter  # noqa: E402


class RealtimeIdleSkipWiringTest(unittest.TestCase):
    def _make_manager(self) -> ConfigManager:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return ConfigManager(Path(tmp.name) / "config.yaml")

    def test_cli_parser_accepts_realtime_processing(self):
        parser = argparse.ArgumentParser()
        _add_audio_arguments(parser)
        parsed = parser.parse_args(["--realtime_processing"])
        self.assertTrue(parsed.realtime_processing)

    def test_url_source_enables_realtime_processing_and_idle_skip(self):
        manager = self._make_manager()
        cfg = manager.get_config()
        cfg["input"]["audio_source"] = "url"
        cfg["input"]["url"] = "https://youtu.be/example_live"
        cfg["audio_slicing_vad"]["slicing_mode"] = "omnivad_native"
        cfg["audio_slicing_vad"]["omnivad_min_silence_frame"] = 25
        cfg["translation"]["subtitle_assembler_wait_ms"] = 200

        args = manager.to_main_args(cfg)
        self.assertTrue(args["realtime_processing"])

        segmenter = create_subtitle_segmenter(args)
        self.assertTrue(segmenter.assembler_skip_idle_wait)
        self.assertGreater(segmenter.min_next_audio_ms, 200.0)

    def test_file_source_keeps_realtime_processing_disabled(self):
        manager = self._make_manager()
        cfg = manager.get_config()
        cfg["input"]["audio_source"] = "file"
        cfg["input"]["url"] = "sample.wav"

        args = manager.to_main_args(cfg)
        self.assertFalse(args["realtime_processing"])

    def test_explicit_false_overrides_url_default(self):
        manager = self._make_manager()
        cfg = manager.get_config()
        cfg["input"]["audio_source"] = "url"
        cfg["input"]["url"] = "https://youtu.be/example_live"
        cfg["input"]["realtime_processing"] = False

        args = manager.to_main_args(cfg)
        self.assertFalse(args["realtime_processing"])


if __name__ == "__main__":
    unittest.main()
