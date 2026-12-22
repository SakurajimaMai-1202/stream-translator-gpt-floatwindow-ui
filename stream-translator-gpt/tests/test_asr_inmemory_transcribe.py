from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from stream_translator_gpt.audio_transcriber import (
    NemoASRTranscriber,
    SenseVoiceTranscriber,
    _prepare_inmemory_audio,
)


def _make_nemo(model, *, torch_dtype=None) -> NemoASRTranscriber:
    transcriber = NemoASRTranscriber.__new__(NemoASRTranscriber)
    transcriber.model = model
    transcriber.torch_dtype = torch_dtype
    transcriber._prefer_inmemory_audio = True
    return transcriber


def _make_sensevoice(model, *, language="auto") -> SenseVoiceTranscriber:
    transcriber = SenseVoiceTranscriber.__new__(SenseVoiceTranscriber)
    transcriber.model = model
    transcriber.language = language
    transcriber._prefer_inmemory_audio = True
    return transcriber


def test_prepare_inmemory_audio_sanitizes_and_makes_1d_contiguous_float32():
    raw_2d = np.array(
        [[np.nan, np.inf, -np.inf, 2.5], [-3.0, 0.25, -0.5, 1.0]],
        dtype=np.float64,
    )[:, ::2]
    assert not raw_2d.flags["C_CONTIGUOUS"]

    prepared = _prepare_inmemory_audio(raw_2d)

    assert prepared.dtype == np.float32
    assert prepared.ndim == 1
    assert prepared.flags["C_CONTIGUOUS"]
    np.testing.assert_allclose(prepared, np.array([0.0, 0.0, -1.0, -0.5], dtype=np.float32))


def test_nemo_transcribe_uses_inmemory_ndarray_without_temp_wav():
    received = []

    def fake_transcribe(inputs, batch_size=1, return_hypotheses=False):
        assert batch_size == 1
        assert return_hypotheses is False
        assert isinstance(inputs, list) and len(inputs) == 1
        received.append(inputs[0])
        return ["hello world"]

    transcriber = _make_nemo(SimpleNamespace(transcribe=fake_transcribe))
    write_wav_spy = Mock(side_effect=AssertionError("_write_temp_wav must not be called"))
    transcriber._write_temp_wav = write_wav_spy

    raw = np.array([np.nan, np.inf, -np.inf, 1.8, -2.2, 0.5], dtype=np.float64)[::1]
    text, timestamps = transcriber.transcribe(raw)

    assert text == "hello world"
    assert timestamps is None
    assert transcriber._prefer_inmemory_audio is True
    write_wav_spy.assert_not_called()
    assert len(received) == 1
    arr = received[0]
    assert isinstance(arr, np.ndarray)
    assert arr.dtype == np.float32
    assert arr.ndim == 1
    assert arr.flags["C_CONTIGUOUS"]
    np.testing.assert_allclose(arr, np.array([0.0, 0.0, 0.0, 1.0, -1.0, 0.5], dtype=np.float32))


def test_sensevoice_transcribe_uses_inmemory_ndarray_without_temp_wav():
    received = []

    def fake_generate(*, input, **kwargs):
        received.append((input, kwargs))
        return [{"text": "<|zh|><|NEUTRAL|>你好世界"}]

    transcriber = _make_sensevoice(SimpleNamespace(generate=fake_generate), language="zh")
    write_wav_spy = Mock(side_effect=AssertionError("_write_temp_wav must not be called"))
    transcriber._write_temp_wav = write_wav_spy

    non_contiguous = np.array([0.2, 99.0, np.nan, -5.0, np.inf, -0.4], dtype=np.float64)[::2]
    assert not non_contiguous.flags["C_CONTIGUOUS"]

    text, timestamps = transcriber.transcribe(non_contiguous)

    assert text == "你好世界"
    assert timestamps is None
    assert transcriber._prefer_inmemory_audio is True
    write_wav_spy.assert_not_called()
    assert len(received) == 1
    arr, kwargs = received[0]
    assert isinstance(arr, np.ndarray)
    assert arr.dtype == np.float32
    assert arr.ndim == 1
    assert arr.flags["C_CONTIGUOUS"]
    assert kwargs["language"] == "zh"
    np.testing.assert_allclose(arr, np.array([0.2, 0.0, 0.0], dtype=np.float32))


@pytest.mark.parametrize("exc_cls", [TypeError, ValueError, AttributeError, FileNotFoundError, OSError])
def test_nemo_falls_back_to_temp_wav_and_remembers_preference(exc_cls):
    calls = []
    seen_wav_paths = []

    def path_only_transcribe(inputs, batch_size=1, return_hypotheses=False):
        item = inputs[0]
        calls.append(type(item))
        if not isinstance(item, (str, Path)):
            raise exc_cls("path string required")
        wav_path = Path(item)
        assert wav_path.exists()
        seen_wav_paths.append(wav_path)
        return [f"ok-{len(seen_wav_paths)}"]

    transcriber = _make_nemo(SimpleNamespace(transcribe=path_only_transcribe))
    real_write_temp_wav = NemoASRTranscriber._write_temp_wav
    write_wav_spy = Mock(side_effect=real_write_temp_wav)
    transcriber._write_temp_wav = write_wav_spy

    audio = np.array([0.1, -0.2, 0.3], dtype=np.float32)

    text1, ts1 = transcriber.transcribe(audio)
    assert (text1, ts1) == ("ok-1", None)
    assert transcriber._prefer_inmemory_audio is False
    assert calls == [np.ndarray, str]
    assert write_wav_spy.call_count == 1
    assert not seen_wav_paths[0].exists()

    # Second call should go directly to WAV without retrying ndarray or triggering exception again.
    text2, ts2 = transcriber.transcribe(audio)
    assert (text2, ts2) == ("ok-2", None)
    assert calls == [np.ndarray, str, str]
    assert write_wav_spy.call_count == 2
    assert not seen_wav_paths[1].exists()


@pytest.mark.parametrize("exc_cls", [TypeError, ValueError, AttributeError, FileNotFoundError, OSError])
def test_sensevoice_falls_back_to_temp_wav_and_remembers_preference(exc_cls):
    calls = []
    seen_wav_paths = []

    def path_only_generate(*, input, **kwargs):
        calls.append(type(input))
        if not isinstance(input, (str, Path)):
            raise exc_cls("path string required")
        wav_path = Path(input)
        assert wav_path.exists()
        seen_wav_paths.append(wav_path)
        return [{"text": f"<|ja|>結果{len(seen_wav_paths)}"}]

    transcriber = _make_sensevoice(SimpleNamespace(generate=path_only_generate), language="ja")
    real_write_temp_wav = SenseVoiceTranscriber._write_temp_wav
    write_wav_spy = Mock(side_effect=real_write_temp_wav)
    transcriber._write_temp_wav = write_wav_spy

    audio = np.array([0.1, -0.2, 0.3], dtype=np.float32)

    text1, ts1 = transcriber.transcribe(audio)
    assert (text1, ts1) == ("結果1", None)
    assert transcriber._prefer_inmemory_audio is False
    assert calls == [np.ndarray, str]
    assert write_wav_spy.call_count == 1
    assert not seen_wav_paths[0].exists()

    # Second call should go directly to WAV without retrying ndarray or triggering exception again.
    text2, ts2 = transcriber.transcribe(audio)
    assert (text2, ts2) == ("結果2", None)
    assert calls == [np.ndarray, str, str]
    assert write_wav_spy.call_count == 2
    assert not seen_wav_paths[1].exists()


def test_nemo_and_sensevoice_do_not_fallback_on_cuda_oom():
    def oom_transcribe(*args, **kwargs):
        raise RuntimeError("CUDA out of memory")

    nemo = _make_nemo(SimpleNamespace(transcribe=oom_transcribe))
    nemo._write_temp_wav = Mock(side_effect=AssertionError("should not fallback on CUDA OOM"))
    with pytest.raises(RuntimeError, match="CUDA out of memory"):
        nemo.transcribe(np.array([0.1, 0.2], dtype=np.float32))
    assert nemo._prefer_inmemory_audio is True

    def oom_generate(*args, **kwargs):
        raise RuntimeError("CUDA out of memory")

    sv = _make_sensevoice(SimpleNamespace(generate=oom_generate))
    sv._write_temp_wav = Mock(side_effect=AssertionError("should not fallback on CUDA OOM"))
    with pytest.raises(RuntimeError, match="CUDA out of memory"):
        sv.transcribe(np.array([0.1, 0.2], dtype=np.float32))
    assert sv._prefer_inmemory_audio is True


@pytest.mark.parametrize("exc", [
    ValueError("invalid tensor shape"),
    AttributeError("model has no attribute decoder"),
    FileNotFoundError("missing tokenizer.model"),
    OSError("disk full"),
    OSError("CUDA driver initialization failed"),
])
def test_non_path_incompatibility_errors_do_not_trigger_permanent_wav_fallback(exc):
    """Unrelated runtime/hardware/disk errors must propagate and keep _prefer_inmemory_audio=True."""
    transcriber = NemoASRTranscriber.__new__(NemoASRTranscriber)
    transcriber._prefer_inmemory_audio = True
    transcriber.torch_dtype = None

    class FailingModel:
        def transcribe(self, *args, **kwargs):
            raise exc

    transcriber.model = FailingModel()
    with pytest.raises(type(exc)):
        transcriber.transcribe(np.zeros(1600, dtype=np.float32))
    assert transcriber._prefer_inmemory_audio is True
