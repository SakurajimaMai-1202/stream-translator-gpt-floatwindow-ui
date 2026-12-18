import ast
import json
from pathlib import Path
import unittest
from unittest.mock import Mock


PREFIX = "__ST_SUBTITLE_EVENT__"
EVENT = PREFIX + '{"segment_id":1}'
DATA = {"segment_id": 1}


class SubtitleStdoutTest(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / "core" / "translator.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {"_parse_structured_subtitle_event", "_split_stdout_line"}
        nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
        self.log = Mock()
        ns = dict(json=json, logger=self.log, _SUBTITLE_EVENT_PREFIX=PREFIX)
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), ns)
        self.split = ns["_split_stdout_line"]

    def test_trailing_log(self):
        self.assertEqual(list(self.split(EVENT + "[DEBUG] response")), [DATA, "[DEBUG] response"])

    def test_leading_log(self):
        self.assertEqual(list(self.split("[ERROR] failed" + EVENT)), ["[ERROR] failed", DATA])

    def test_multiple_events_and_embedded_marker(self):
        second = {"original": PREFIX}
        self.assertEqual(list(self.split(EVENT + "  " + PREFIX + json.dumps(second))), [DATA, second])

    def test_invalid_warns_and_recovers(self):
        self.assertEqual(list(self.split(PREFIX + "{broken" + EVENT)), [None, DATA])
        self.log.warning.assert_called_once()
        self.assertIn("Invalid structured subtitle event:", self.log.warning.call_args.args[0])

    def test_plain_line_untouched(self):
        line = "  traceback detail  "
        self.assertEqual(list(self.split(line)), [line])
