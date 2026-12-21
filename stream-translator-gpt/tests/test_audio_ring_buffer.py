from queue import SimpleQueue
from threading import Event, Thread
import unittest

import numpy as np

from stream_translator_gpt.audio_ring_buffer import StartupAudioRingBuffer
from stream_translator_gpt.common import AUDIO_STREAM_GAP, SAMPLE_RATE, SAMPLES_PER_FRAME


class StartupAudioRingBufferTests(unittest.TestCase):
    def test_default_capacities_and_validation(self):
        for mode, seconds in (("low_latency", 5), ("full_capture", 30)):
            with self.subTest(mode=mode):
                ring = StartupAudioRingBuffer(mode=mode)
                ring.push(np.zeros(31 * SAMPLE_RATE, dtype=np.float32))
                stats = ring.stats()
                self.assertEqual(stats.mode, mode)
                self.assertEqual(stats.max_seconds, seconds)
                self.assertEqual(stats.buffered_samples, seconds * SAMPLE_RATE)

        for kwargs in (
            {"mode": "invalid"},
            {"sample_rate": 0},
            {"sample_rate": -1},
            {"max_seconds": 0},
            {"max_seconds": -1},
            {"max_seconds": float("nan")},
            {"max_seconds": float("inf")},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                StartupAudioRingBuffer(**kwargs)

    def test_fifo_copies_frames_and_collapses_gaps(self):
        ring = StartupAudioRingBuffer()
        source = np.arange(SAMPLES_PER_FRAME * 2, dtype=np.float64)[::2]
        expected = source.astype(np.float32)
        self.assertTrue(ring.push(source.reshape(2, -1)))
        source[:] = -1
        self.assertTrue(ring.push(AUDIO_STREAM_GAP))
        self.assertTrue(ring.push(AUDIO_STREAM_GAP))
        self.assertFalse(ring.push(np.empty(0)))
        self.assertTrue(ring.push(expected + 1))

        output = SimpleQueue()
        self.assertEqual(ring.drain_to_queue(output), 3)
        first = output.get_nowait()
        self.assertEqual(first.dtype, np.float32)
        self.assertEqual(first.shape, (SAMPLES_PER_FRAME,))
        self.assertTrue(first.flags.c_contiguous)
        np.testing.assert_array_equal(first, expected)
        self.assertIs(output.get_nowait(), AUDIO_STREAM_GAP)
        np.testing.assert_array_equal(output.get_nowait(), expected + 1)
        self.assertTrue(output.empty())
        self.assertTrue(ring.stats().drained)
        self.assertEqual(ring.stats().buffered_frames, 0)
        self.assertEqual(ring.stats().memory_bytes, 0)
        self.assertFalse(ring.push(expected))
        self.assertEqual(ring.drain_to_queue(output), 0)

    def test_eviction_keeps_latest_five_seconds(self):
        ring = StartupAudioRingBuffer()
        for second in range(8):
            if second in (3, 5):
                ring.push(AUDIO_STREAM_GAP)
            ring.push(np.full(SAMPLE_RATE, second, dtype=np.float32))

        stats = ring.stats()
        self.assertEqual(stats.buffered_frames, 5)
        self.assertEqual(stats.buffered_samples, 5 * SAMPLE_RATE)
        self.assertEqual(stats.buffered_seconds, 5)
        self.assertEqual(stats.dropped_frames, 3)
        self.assertEqual(stats.dropped_samples, 3 * SAMPLE_RATE)
        self.assertEqual(stats.dropped_seconds, 3)
        self.assertEqual(stats.memory_bytes, 5 * SAMPLE_RATE * 4)
        delivered = []
        self.assertEqual(ring.drain_to_queue(None, put_fn=delivered.append), 6)
        self.assertIs(delivered[2], AUDIO_STREAM_GAP)
        for frame, second in zip(delivered[:2] + delivered[3:], range(3, 8)):
            np.testing.assert_array_equal(frame, np.full(SAMPLE_RATE, second))

    def test_oversized_frame_keeps_only_its_tail(self):
        ring = StartupAudioRingBuffer(sample_rate=4, max_seconds=1)
        ring.push([99, 99])
        ring.push(AUDIO_STREAM_GAP)
        ring.push(np.arange(10))
        stats = ring.stats()
        self.assertEqual(stats.dropped_frames, 2)
        self.assertEqual(stats.dropped_samples, 8)
        self.assertEqual(stats.memory_bytes, 16)
        delivered = []
        self.assertEqual(ring.drain_to_queue(None, put_fn=delivered.append), 1)
        np.testing.assert_array_equal(delivered[0], [6, 7, 8, 9])
        self.assertTrue(delivered[0].flags.owndata)

    def test_cancel_counts_frames_only(self):
        marker = object()
        ring = StartupAudioRingBuffer(gap_sentinel=marker)
        ring.push(marker)
        ring.push([1])
        ring.push(marker)
        self.assertEqual(ring.cancel(), 1)
        stats = ring.stats()
        self.assertTrue(stats.cancelled)
        self.assertEqual(stats.buffered_frames, 0)
        self.assertEqual(stats.memory_bytes, 0)
        self.assertEqual(stats.dropped_frames, 0)
        self.assertEqual(ring.cancel(), 0)
        self.assertFalse(ring.push(marker))
        self.assertFalse(ring.push([2]))
        self.assertEqual(ring.drain_to_queue(SimpleQueue()), 0)

    def test_producer_races_with_drain_or_cancel(self):
        for operation in ("drain", "cancel"):
            with self.subTest(operation=operation):
                ring = StartupAudioRingBuffer(sample_rate=128, max_seconds=1)
                ready = Event()
                start = Event()
                accepted = []

                def produce():
                    accepted.append(ring.push([0]))
                    ready.set()
                    if start.wait(5):
                        for value in range(1, 128):
                            accepted.append(ring.push([value]))

                producer = Thread(target=produce, daemon=True)
                producer.start()
                self.assertTrue(ready.wait(5))
                start.set()
                delivered = []
                if operation == "drain":
                    count = ring.drain_to_queue(None, put_fn=delivered.append)
                else:
                    count = ring.cancel()
                producer.join(5)
                self.assertFalse(producer.is_alive())
                self.assertEqual(len(accepted), 128)
                self.assertEqual(accepted, [True] * count + [False] * (128 - count))
                self.assertEqual(ring.stats().memory_bytes, 0)
                if operation == "drain":
                    self.assertEqual([frame.item() for frame in delivered], list(range(count)))


if __name__ == "__main__":
    unittest.main()
