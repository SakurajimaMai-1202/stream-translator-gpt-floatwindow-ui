import argparse
import queue
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import numpy as np
import pytest

from stream_translator_gpt import pipeline_runner as runner
from stream_translator_gpt.common import AudioSourceQueue, TranslationTask


def test_pending_hooks_keep_first_id():
    candidates, finals = [], []
    incoming, outgoing = queue.SimpleQueue(), queue.SimpleQueue()

    def candidate(key, text):
        candidates.append((key, text))
        raise ValueError()

    segmenter = runner.SubtitleSegmenter(on_provisional_candidate=candidate,
                                         on_segment_finalized=finals.append)
    for i, text in enumerate(('hello', 'world')):
        task = TranslationTask(None, (i, i + 1))
        task.transcript = text
        if not i:
            task.segment_id = None
        incoming.put(task)
    incoming.put(None)
    segmenter.loop(incoming, outgoing)
    result = outgoing.get_nowait()
    assert candidates == [(1, 'hello'), (1, result.transcript)]
    assert finals == [result.segment_id] == [1]


def test_concurrent_handoff():
    draining, writing = threading.Event(), threading.Event()

    class Target(AudioSourceQueue):
        def put(self, item, **kwargs):
            if item[0] == 1:
                draining.set()
                assert writing.wait(2)
            super().put(item, **kwargs)

    target = Target()
    adapter = runner.StartupBufferedAudioQueue(target, 'low_latency')
    for value in (1, 2):
        adapter.put(np.array([value]))
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(adapter.flush_and_passthrough)
        assert draining.wait(2)
        writing.set()
        adapter.put(np.array([3]))
        future.result()
    assert [target.get_nowait()[0] for _ in range(3)] == [1, 2, 3]


def test_cancel_and_eof():
    target = AudioSourceQueue()
    adapter = runner.StartupBufferedAudioQueue(target, 'full_capture')
    adapter.put(np.ones(50))
    adapter.cancel()
    assert adapter._ring.stats().memory_bytes == 0
    adapter.flush_and_passthrough()
    assert target.empty()
    adapter = runner.StartupBufferedAudioQueue(target, 'low_latency')
    adapter.put(runner.AUDIO_STREAM_GAP)
    adapter.put(None)
    assert target.get_nowait() is runner.AUDIO_STREAM_GAP
    assert target.get_nowait() is None


def test_preview_events():
    events = []
    options = dict(provisional_translation_mode='original_preview', emit_json_events=True)
    controller = runner.create_provisional_controller(options, None, events.append)
    controller.submit(7, 'hello world')
    controller.flush_sync()
    controller.cancel(7)
    assert [e['state'] for e in events] == ['provisional', 'cancelled']
    assert all(e['timestamp'] == 'provisional:7' and e['segment_id'] == 7 for e in events)


def test_early_capture_cleanup(monkeypatch):
    source = Mock()
    started = threading.Event()
    source.loop.side_effect = lambda output_queue: started.set()
    monkeypatch.setattr(runner, 'create_audio_getter', lambda *args: source)
    monkeypatch.setattr(runner, 'configure_logging', Mock())
    monkeypatch.setattr(runner, 'configure_utf8_stdio', Mock())

    def load(options):
        assert started.wait(2)
        raise RuntimeError('load failed')

    with pytest.raises(RuntimeError, match='load failed'):
        runner.run_inprocess_pipeline('device', dict(startup_audio_buffer_mode='low_latency'),
                                      None, load_asr=load)
    source.stop.assert_called_once()


def test_cli_modes(monkeypatch):
    from stream_translator_gpt import main
    parse = argparse.ArgumentParser.parse_args

    def check(parser):
        args = parse(parser)
        assert args.provisional_translation_mode == 'provisional_translate'
        assert args.startup_audio_buffer_mode == 'full_capture'
        raise SystemExit(0)

    monkeypatch.setattr(sys, 'argv', ['cli', 'device', '--provisional_translation_mode',
                                      'provisional_translate', '--startup_audio_buffer_mode', 'full_capture'])
    monkeypatch.setattr(main, 'configure_logging', Mock())
    monkeypatch.setattr(main, 'configure_utf8_stdio', Mock())
    monkeypatch.setattr(argparse.ArgumentParser, 'parse_args', check)
    with pytest.raises(SystemExit) as exc:
        main.cli()
    assert exc.value.code == 0
