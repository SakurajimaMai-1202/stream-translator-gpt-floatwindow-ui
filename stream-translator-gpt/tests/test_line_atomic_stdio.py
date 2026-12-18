import io
import json
from pathlib import Path
import subprocess
import os
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from stream_translator_gpt import common
from stream_translator_gpt.common import _LineAtomicStream, configure_utf8_stdio


class LineAtomicStreamTest(unittest.TestCase):
    def test_unbuffered_subprocess_events(self):
        script = r"""
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from stream_translator_gpt.common import configure_utf8_stdio, emit_subtitle_event

configure_utf8_stdio()
sys.setswitchinterval(0.0001)
barrier = threading.Barrier(8)
def worker(i):
    barrier.wait(timeout=5)
    for j in range(250):
        key = f"{i}:{j}"
        if i % 2:
            print("log", key, flush=True)
        else:
            emit_subtitle_event(dict(timestamp="t", segment_id=key, original="\u5b57\u5e55"))

with ThreadPoolExecutor(max_workers=8) as pool:
    list(pool.map(worker, range(8)))
"""
        result = subprocess.run(
            [sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[1],
            env=dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8"),
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.endswith("\n"))
        events, logs, seqs = [], [], []
        for line in result.stdout.split("\n")[:-1]:
            if line.startswith(common.SUBTITLE_EVENT_PREFIX):
                event = json.loads(line.removeprefix(common.SUBTITLE_EVENT_PREFIX))
                seqs.append(event.pop("event_seq"))
                events.append(event)
            else:
                logs.append(line)
        self.assertCountEqual(logs, [f"log {i}:{j}" for i in range(1, 8, 2) for j in range(250)])
        self.assertEqual(len(events), 1000)
        self.assertEqual(len(set(seqs)), 1000)
        for i in range(0, 8, 2):
            self.assertEqual([d for d in events if d["segment_id"].startswith(f"{i}:")],
                             [dict(timestamp="t", segment_id=f"{i}:{j}", original="\u5b57\u5e55")
                              for j in range(250)])

    def test_recycled_thread_id(self):
        sink = io.StringIO()
        stream = _LineAtomicStream(sink)
        self.addCleanup(stream.close)
        with patch.object(threading, "current_thread", return_value=threading.Thread()):
            stream.write("old")
        stream.write("new\n")
        self.assertEqual(sink.getvalue(), "old\nnew\n")

    def test_exit_drain_skips_busy_lock(self):
        stream = _LineAtomicStream(io.StringIO())
        self.addCleanup(stream.close)
        ready = threading.Event()
        release = threading.Event()

        def hold():
            with stream._lock:
                ready.set()
                release.wait(30)

        with ThreadPoolExecutor(1) as pool:
            pool.submit(hold)
            try:
                self.assertTrue(ready.wait(2))
                stream._drain()
                self.assertFalse(stream._lock.acquire(blocking=False))
            finally:
                release.set()

    def test_concurrent_prints(self):
        sink = io.StringIO()
        stream = _LineAtomicStream(sink)
        self.addCleanup(stream.close)
        barrier = threading.Barrier(12)

        def worker(i):
            # Force all threads to have pending text at the same time.
            stream.write(str(i))
            barrier.wait(timeout=10)
            print(":start", file=stream, flush=True)
            for j in range(100):
                print(f"{i}:{j}", file=stream, flush=True)

        with ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(worker, range(12)))
        self.assertCountEqual(sink.getvalue().splitlines(),
                              [f"{i}:{j}" for i in range(12) for j in ["start", *range(100)]])

    def test_install_once_and_delegate(self):
        with patch.object(common, "_event_stdout", None), patch.dict(os.environ), \
                patch.object(sys, "stdout", io.StringIO()) as out, \
                patch.object(sys, "stderr", io.StringIO()) as err:
            configure_utf8_stdio()
            streams = sys.stdout, sys.stderr
            configure_utf8_stdio()
            for stream, original, sink in zip((sys.stdout, sys.stderr), streams, (out, err)):
                self.addCleanup(stream.close)
                self.assertIsInstance(stream, _LineAtomicStream)
                self.assertIs(stream, original)
                self.assertEqual(stream.encoding, sink.encoding)
                self.assertEqual(stream.isatty(), sink.isatty())
                self.assertIs(stream.fileno.__self__, sink)
            print("out")
            print("err", file=sys.stderr)
            self.assertEqual(out.getvalue(), "out\n")
            self.assertEqual(err.getvalue(), "err\n")

    def test_close_drains_exited_worker(self):
        class Sink(io.StringIO):
            def close(self):
                self.saved = self.getvalue()
                super().close()

        sink = Sink()
        stream = _LineAtomicStream(sink)
        with ThreadPoolExecutor(1) as pool:
            pool.submit(stream.write, "done\npartial").result()
        stream.flush()
        self.assertEqual(sink.getvalue(), "done\n")
        stream.close()
        self.assertEqual(sink.saved, "done\npartial\n")

    def test_large_partial_is_bounded(self):
        sink = io.StringIO()
        stream = _LineAtomicStream(sink)
        self.addCleanup(stream.close)
        text = "x" * 65537
        stream.write(text)
        self.assertEqual(sink.getvalue(), text)


    def test_flush_writes_carriage_return_progress(self):
        sink = io.StringIO()
        stream = _LineAtomicStream(sink)
        self.addCleanup(stream.close)
        stream.write("\r 10%|#")
        self.assertEqual(sink.getvalue(), "")
        stream.flush()
        self.assertEqual(sink.getvalue(), "\r 10%|#")


class NoStdoutTest(unittest.TestCase):
    def test_emit_without_stdout_is_a_no_op(self):
        with patch.object(common, "_event_stdout", None), patch.object(sys, "stdout", None):
            common.emit_subtitle_event({"timestamp": "t", "segment_id": 1})
