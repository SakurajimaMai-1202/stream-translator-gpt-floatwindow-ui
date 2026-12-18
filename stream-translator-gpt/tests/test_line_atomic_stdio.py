import io
import os
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from stream_translator_gpt import common
from stream_translator_gpt.common import _LineAtomicStream, configure_utf8_stdio


class LineAtomicStreamTest(unittest.TestCase):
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
