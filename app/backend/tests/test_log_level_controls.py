"""Focused logging checks runnable with unittest, without Qt or the engine stack."""
import ast
import importlib.util
import io
import json
import logging
import math
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[3]


def extract(relative, names, namespace, class_name=None):
    tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
    body = tree.body
    if class_name:
        body = next(node.body for node in body if isinstance(node, ast.ClassDef) and node.name == class_name)
    nodes = [node for node in body if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), relative, "exec"), namespace)
    return namespace


class LogLevelControlsTest(unittest.TestCase):
    def translator(self):
        return extract("app/backend/core/translator.py",
                       {"_SubtitleSummary", "_engine_stderr_level", "_write_engine_stderr"},
                       dict(logging=logging, logger=Mock(), math=math, threading=threading, time=time))

    def test_console_hosts(self):
        levels = SimpleNamespace(InfoMessageLevel=0, WarningMessageLevel=1, ErrorMessageLevel=2)
        for path, cls, method in [("app/windows.py", "CustomWebPage", "javaScriptConsoleMessage"),
                                  ("app/webview2_host.py", "WebView2Host", "_console")]:
            # Locate the owning class without importing native GUI dependencies.
            tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
            cls = next(n.name for n in tree.body if isinstance(n, ast.ClassDef)
                       and any(isinstance(m, ast.FunctionDef) and m.name == method for m in n.body))
            log = Mock()
            ns = extract(path, {method}, dict(logger=log, json=json, ui_perf=Mock(),
                         QWebEnginePage=SimpleNamespace(JavaScriptConsoleMessageLevel=levels)), cls)
            for value, expected in [("log", "debug"), ("info", "debug"), ("warning", "warning"),
                                    ("error", "error"), ("unknown", "debug")]:
                log.reset_mock()
                if method == "_console":
                    ns[method](None, None, SimpleNamespace(ParameterObjectAsJson=json.dumps({"type": value})))
                else:
                    ns[method](None, {"info": 0, "warning": 1, "error": 2}.get(value, 99), "text", 1, "")
                getattr(log, expected).assert_called_once()

    def test_stderr_live_gate(self):
        ns = self.translator()
        root = logging.getLogger()
        old = root.level
        try:
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "stderr.log"
                root.setLevel(logging.INFO)
                ns["_write_engine_stderr"](path, "[DEBUG] hidden", "[DEBUG] hidden")
                self.assertFalse(path.exists())
                for line in ["[INFO] start", "[WARNING] warning", "[ERROR] failed", "Traceback:"]:
                    ns["_write_engine_stderr"](path, line, line)
                root.setLevel(logging.DEBUG)
                ns["_write_engine_stderr"](path, "[DEBUG] secret", "[DEBUG] redacted")
                root.setLevel(logging.INFO)
                ns["_write_engine_stderr"](path, "[DEBUG] hidden again", "hidden again")
                content = path.read_text(encoding="utf-8")
                self.assertIn("redacted", content)
                self.assertIn("Traceback:", content)
                self.assertNotIn("hidden", content)
        finally:
            root.setLevel(old)

    def test_summary_windows_and_final(self):
        ns = self.translator()
        now = [0.0]
        summary = ns["_SubtitleSummary"]("task-1", clock=lambda: now[0])
        summary.add({"total_latency_ms": 100, "asr_latency_ms": 10})
        now[0] = 59
        summary.add({"total_latency_ms": 200, "llm_latency_ms": 20,
                     "translation_queue_latency_ms": 5})
        ns["logger"].info.assert_not_called()
        now[0] = 60
        summary.add({})
        message = ns["logger"].info.call_args.args[1]
        self.assertIn("subtitles=2 total_ms p50=150.0 p95=195.0", message)
        self.assertIn("asr_ms p95=10.0 llm_ms p95=20.0 queue_ms p95=5.0", message)
        summary.finish()
        self.assertIn("final: subtitles=1 task_total=3", ns["logger"].info.call_args.args[1])
        summary.finish()
        self.assertEqual(ns["logger"].info.call_count, 2)
        empty = ns["_SubtitleSummary"]("empty", clock=lambda: now[0])
        now[0] = 180
        empty.add({})  # No empty periodic summary.
        self.assertEqual(ns["logger"].info.call_count, 2)
        empty.finish()
        zero = ns["_SubtitleSummary"]("zero")
        zero.finish()
        self.assertIn("final: subtitles=0 task_total=0", ns["logger"].info.call_args.args[1])

    def test_summary_counts_resent_subtitle_once(self):
        ns = self.translator()
        summary = ns["_SubtitleSummary"]("task-2")
        summary.add({"segment_id": 7, "original": "a"})
        summary.add({"segment_id": 7, "translated": "b", "total_latency_ms": 300})
        summary.add({"segment_id": 7, "translated": "b", "total_latency_ms": 900})
        summary.finish()
        message = ns["logger"].info.call_args.args[1]
        self.assertIn("final: subtitles=1 total_ms p50=300.0 p95=300.0", message)
        self.assertIn("task_total=1", message)

    def stdout_reader(self, lines):
        tree = ast.parse((ROOT / "app/backend/core/translator.py").read_text(encoding="utf-8"))
        reader = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "read_output")
        log = Mock()
        context = SimpleNamespace(config={}, stop_requested=False, asr_ready=False,
                                  process=SimpleNamespace(stdout=lines), _broadcast=Mock())
        ns = dict(self=context, logger=log, re=__import__("re"), json=json, **{n: getattr(__import__("typing"), n) for n in ("List", "Dict", "Any", "Optional", "FrozenSet")},
                  command_secrets=[], cmd=[], _SUBTITLE_EVENT_PREFIX="__ST_SUBTITLE_EVENT__",
                  _ASR_READY_EVENT="__ST_ASR_READY__")
        extract("app/backend/core/translator.py",
                {"_redact_engine_output", "_log_engine_output", "_diagnostic_status",
                 "_redact_command_args", "_extract_latency_metrics",
                 "_split_stdout_line", "_parse_structured_subtitle_event"}, ns)
        exec(compile(ast.Module(body=[reader], type_ignores=[]), "stdout_reader", "exec"), ns)
        ns["read_output"]()
        return context, log

    def test_stdout_glued_and_malformed_diagnostics(self):
        prefix = "__ST_SUBTITLE_EVENT__"
        data = {"timestamp": "t", "segment_id": 7, "original": "\u5b57\u5e55\r\n\u0085\u2028" + "x" * 70000}
        wire = ("[DEBUG] repr(" + prefix + "{example}) [Latency: ASR 1..2ms]\r"
                + prefix + '{"timestamp":' + "[" * 2000 + "\n"
                + "[DEBUG] before" + prefix + json.dumps(data, ensure_ascii=False)
                + "[DEBUG] after\r\n")
        context, log = self.stdout_reader(io.TextIOWrapper(io.BytesIO(wire.encode()), encoding="utf-8"))
        self.assertEqual([c.args[0] for c in context._broadcast.call_args_list],
                         [{"type": "subtitle", "data": data}])
        log.warning.assert_called_once()
        log.debug.assert_any_call("%s%s", "[STDOUT] ", "[DEBUG] before")
        log.debug.assert_any_call("%s%s", "[STDOUT] ", "[DEBUG] after")

    def test_stdout_structured_events_and_diagnostics(self):
        payloads = [{"timestamp": str(i), "segment_id": i, "original": f"字幕 {i}"} for i in range(1, 6)]
        events = ["__ST_SUBTITLE_EVENT__" + json.dumps(data) for data in payloads]
        context, log = self.stdout_reader([
            "[DEBUG] x" + events[0] + "\n",
            events[1] + "[ERROR] GPT 翻譯錯誤: y\n",
            events[2] + events[3] + "\n",
            "__ST_ASR_READY__\n",
            "__ST_SUBTITLE_EVENT__{broken\n",
            events[4] + "\n",
        ])
        broadcasts = [call.args[0] for call in context._broadcast.call_args_list]
        self.assertEqual([event["data"] for event in broadcasts if event["type"] == "subtitle"],
                         payloads)
        self.assertTrue(context.asr_ready)
        self.assertIn({"type": "status", "data": {"asr_ready": True}}, broadcasts)
        log.debug.assert_any_call("%s%s", "[STDOUT] ", "[DEBUG] x")
        log.error.assert_called_once_with("%s", "GPT 翻譯錯誤: y")
        log.warning.assert_called_once()
        self.assertIn("Invalid structured subtitle event:", log.warning.call_args.args[0])

    def test_stdout_traceback_ends_before_legacy_subtitle(self):
        context, log = self.stdout_reader([
            "Traceback (most recent call last):\n", '  File "worker.py", line 1\n',
            "ValueError: failed\n", "00:00:01,000 --> 00:00:02,000 字幕\n"])
        self.assertEqual(log.error.call_count, 3)
        self.assertEqual(context._broadcast.call_args.args[0]["data"]["original"], "字幕")

    def test_stdout_chained_traceback(self):
        for chain in ("During handling of the above exception, another exception occurred:",
                      "The above exception was the direct cause of the following exception:"):
            context, log = self.stdout_reader([
                "Traceback (most recent call last):", "  first frame", "ValueError: first", "",
                chain, "", "Traceback (most recent call last):", "  second frame",
                "RuntimeError: second", "字幕"])
            self.assertEqual(log.error.call_count, 7)
            subtitles = [c.args[0]["data"]["original"] for c in context._broadcast.call_args_list]
            self.assertIn("字幕", subtitles)

    def test_stdout_traceback_cap_and_prefixes(self):
        context, log = self.stdout_reader(["Traceback (most recent call last):"] +
                                          ["  frame"] * 199 + ["字幕"])
        self.assertEqual(log.error.call_count, 200)
        self.assertEqual(context._broadcast.call_args.args[0]["data"]["original"], "字幕")
        for prefix in ("[INFO]", "[WARNING]", "[ERROR]", "[DEBUG]"):
            context, log = self.stdout_reader(["Traceback (most recent call last):",
                                              prefix + " diagnostic", prefix + " diagnostic", "字幕"])
            self.assertEqual(log.error.call_count, 2 if prefix == "[ERROR]" else 1)
            self.assertEqual(log.warning.call_count, 1 if prefix == "[WARNING]" else 0)
            self.assertEqual(context._broadcast.call_args.args[0]["data"]["original"], "字幕")

    def test_summary_failure_does_not_stop_broadcast(self):
        import threading
        log = Mock()
        ns = extract("app/backend/core/translator.py", {"_broadcast"},
                     dict(logger=log), "TranslationContext")
        context = SimpleNamespace(_summary=Mock(), _subscribers={}, _subscriber_lock=threading.Lock(),
                                  _terminal=None, _last_seq=-1, _sse_id=0, _history=[], task_id="t")
        context._summary.add.side_effect = ValueError("summary failed")
        ns["_broadcast"](context, {"type": "subtitle", "data": {}})
        log.debug.assert_called_once_with("Subtitle summary update failed", exc_info=True)

    def test_summary_zero_and_rotation(self):
        ns = self.translator()
        now = [0]
        summary = ns["_SubtitleSummary"]("rotation", clock=lambda: now[0])
        data = {"segment_id": 0, "timestamp": "first", "total_latency_ms": 10}
        summary.add(data)
        summary.add(dict(data, timestamp="second"))
        self.assertEqual(summary.total, 1)
        now[0] = 60
        summary.add(data)
        self.assertEqual(summary.total, 1)
        self.assertEqual(summary.samples["total_latency_ms"], [])
        now[0] = 120
        summary.add(data)
        self.assertEqual(summary.total, 2)
        self.assertEqual(summary.samples["total_latency_ms"], [10])
        self.assertEqual(summary.previous_seen, set())
        self.assertEqual(summary.previous_sampled, set())

    def test_apply_levels_and_preserve_handlers(self):
        # Load the real module with only its settings dependency substituted.
        import sys
        spec = importlib.util.spec_from_file_location("logging_setup_under_test", ROOT / "app/backend/core/logging_setup.py")
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"backend.config": SimpleNamespace(settings=SimpleNamespace())}):
            spec.loader.exec_module(module)
        root = logging.getLogger()
        old_handlers, old_level = root.handlers[:], root.level
        names = ("uvicorn", "uvicorn.error", "fastapi", "starlette", "py.warnings",
                 "uvicorn.access", "watchfiles", "asyncio", "httpx", "urllib3",
                 "llama.server", "model.download", "test.dedicated")
        old_named = {name: (logging.getLogger(name).level, logging.getLogger(name).handlers[:],
                            logging.getLogger(name).propagate) for name in names}
        root.handlers = []
        try:
            with tempfile.TemporaryDirectory() as directory, patch.object(module, "_install_exception_hook"), patch.object(logging, "captureWarnings"), patch.object(sys, "stdout", io.StringIO()), patch.object(sys, "stderr", io.StringIO()):
                config = Path(directory) / "config.yaml"
                with patch.object(module, "resolve_log_dir", return_value=Path(directory)):
                    config.write_text("general: {log_level: INFO}", encoding="utf-8")
                    module.configure_logging("test", config)
                    with patch.object(module, "get_configured_log_level", return_value=logging.INFO):
                        dedicated = [module.configure_dedicated_file_logger(name, name)
                                     for name in ("llama.server", "model.download", "test.dedicated")]
                    dedicated_handlers = [target.handlers[:] for target in dedicated]
                    handlers = root.handlers[:]
                    for level in ("DEBUG", "INFO", "ERROR"):
                        config.write_text("general: {log_level: " + level + "}", encoding="utf-8")
                        module.apply_configured_log_level(config)
                        for target, original in zip(dedicated, dedicated_handlers):
                            self.assertEqual(target.level, getattr(logging, level))
                            self.assertEqual(target.handlers, original)
                            self.assertTrue(all(h.level == target.level for h in target.handlers))
                        self.assertEqual(root.level, getattr(logging, level))
                        self.assertEqual(root.handlers, handlers)
                        self.assertTrue(all(h.level == root.level for h in handlers))
                        self.assertEqual(logging.getLogger("uvicorn.error").level, root.level)
                        self.assertEqual(logging.getLogger("uvicorn.access").level,
                                         logging.DEBUG if level == "DEBUG" else logging.WARNING)
                    for target in dedicated:
                        module._close_handlers(target)
                    module._close_handlers(root)
        finally:
            root.handlers = old_handlers
            root.setLevel(old_level)
            for name, (level, handlers, propagate) in old_named.items():
                target = logging.getLogger(name)
                target.setLevel(level)
                target.handlers, target.propagate = handlers, propagate

    def test_config_save_applies_only_after_success(self):
        manager = Mock(config_path=Path("config.yaml"))
        apply = Mock()
        ns = extract("app/backend/api/config.py", {"_write_config"},
                     dict(get_config_manager=lambda: manager, apply_configured_log_level=apply,
                          _validate_asr_terms=lambda data, importing=False: 0))
        for method in ("update_config", "replace_config", "reset_to_defaults"):
            ns["_write_config"](method, None if method == "reset_to_defaults" else {})
            apply.assert_called_with(manager.config_path)
        apply.reset_mock()
        manager.update_config.side_effect = ValueError("save failed")
        with self.assertRaises(ValueError):
            ns["_write_config"]("update_config", {})
        apply.assert_not_called()

    def test_gui_mtime_poll(self):
        config = Mock()
        config.stat.return_value.st_mtime_ns = 1
        apply = Mock()
        ns = extract("app/main.py", {"_refresh_log_level"},
                     dict(settings=SimpleNamespace(CONFIG_FILE=config),
                          apply_configured_log_level=apply, logger=Mock()), "UI2Application")
        instance = SimpleNamespace(_log_config_mtime=None)
        poll = ns["_refresh_log_level"]
        poll(instance)
        poll(instance)
        self.assertEqual(apply.call_count, 1)
        config.stat.return_value.st_mtime_ns = 2
        poll(instance)
        self.assertEqual(apply.call_count, 2)
        config.stat.side_effect = OSError("busy")
        poll(instance)
        self.assertEqual(instance._log_config_mtime, 2)

    def test_request_log_opt_in(self):
        path = ROOT / "stream-translator-gpt/stream_translator_gpt/request_log.py"
        spec = importlib.util.spec_from_file_location("request_log_under_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        try:
            with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"STREAM_TRANSLATOR_LOG_DIR": directory}):
                target = Path(directory) / "translation_requests.jsonl"
                for value in (None, "0", "true"):
                    if value is None:
                        os.environ.pop("STREAM_TRANSLATOR_REQUEST_LOG", None)
                    else:
                        os.environ["STREAM_TRANSLATOR_REQUEST_LOG"] = value
                    module._write({"value": "hidden"})
                self.assertFalse(target.exists())
                os.environ["STREAM_TRANSLATOR_REQUEST_LOG"] = "1"
                module._write({"value": "visible"})
                os.environ["STREAM_TRANSLATOR_REQUEST_LOG"] = "0"
                module._write({"value": "hidden"})
                self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"value": "visible"})
                for handler in module._logger.handlers:
                    handler.close()
        finally:
            for handler in module._logger.handlers:
                handler.close()


if __name__ == "__main__":
    unittest.main()
