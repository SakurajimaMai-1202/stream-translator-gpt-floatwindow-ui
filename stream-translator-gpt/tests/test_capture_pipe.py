"""Exercise the OS pipe with a local WAV producer and the installed decoder."""
import queue
import shutil
import sys
import threading

import pytest

from stream_translator_gpt import audio_getter


WAV = """
import os, sys, time, wave
out = sys.stdout.buffer
wav = wave.open(out, 'wb')
wav.setparams((1, 2, 16000, 0, 'NONE', 'NONE'))
"""


@pytest.fixture
def capture(monkeypatch):
    if not shutil.which('ffmpeg'):
        pytest.skip('ffmpeg missing from PATH')
    getter = audio_getter.StreamAudioGetter('https://example.org', 'ba', '', '')
    monkeypatch.setattr(getter, '_source_status', lambda: 'finite')
    monkeypatch.setattr(audio_getter, '_resolve_ffmpeg_dir', lambda: None)
    monkeypatch.setattr(audio_getter, '_resolve_js_runtime_arg', lambda: None)

    def configure(script):
        monkeypatch.setattr(audio_getter, '_build_ytdlp_command',
                            lambda *a, **kw: [sys._base_executable, '-c', WAV + script])
        return getter

    yield configure
    audio_getter.StreamAudioGetter._close_stream(getter)


@pytest.mark.parametrize('code', [0, 7])
def test_decoder_eof(capture, code, monkeypatch):
    getter = capture("""
wav.writeframes(bytes(32000))
wav.close()
out.flush()
os.close(1)
time.sleep(0.2)
os._exit(%d)
""" % code)
    output = queue.SimpleQueue()
    close = getter._close_stream
    exits = []

    def record():
        try:
            exits.append((getter.ffmpeg_process.wait(timeout=2), getter.ytdlp_process.poll()))
        finally:
            close()

    monkeypatch.setattr(getter, '_close_stream', record)
    if code:
        with pytest.raises(RuntimeError):
            getter.loop(output)
    else:
        getter.loop(output)
    assert exits == [(0, code)]
    assert output.get_nowait().nbytes == getter.byte_size


def test_decoder_kill_breaks_producer_pipe(capture):
    getter = capture("""
wav.setnframes(100000000)
try:
    while True:
        wav.writeframesraw(bytes(32768))
except OSError:
    os._exit(17)
""")
    decoder, producer = audio_getter._open_stream('url', 'ba', '', '', getter.temp_dir)
    getter.ffmpeg_process, getter.ytdlp_process = decoder, producer
    assert producer.stdout.closed
    ready = threading.Event()

    def read_sample():
        if decoder.stdout.read(4):
            ready.set()

    reader = threading.Thread(target=read_sample, daemon=True)
    reader.start()
    assert ready.wait(5)
    assert producer.poll() is None
    decoder.kill()
    assert producer.wait(timeout=getter.STOP_TIMEOUT_SECONDS) == 17
    decoder.wait(timeout=2)
