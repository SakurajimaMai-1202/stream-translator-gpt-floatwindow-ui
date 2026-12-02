import sys
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest


@pytest.mark.parametrize("failure", ["platform", "missing_module", "backend_error"])
def test_loopback_failure_never_opens_microphone(monkeypatch, failure):
    from stream_translator_gpt.audio_getter import DeviceAudioGetter

    microphone = Mock()
    monkeypatch.setattr(DeviceAudioGetter, "_init_sounddevice", microphone)
    monkeypatch.setattr(sys, "platform", "linux" if failure == "platform" else "win32")
    backend = SimpleNamespace(PyAudio=Mock(side_effect=OSError("device unavailable")))
    monkeypatch.setitem(sys.modules, "pyaudiowpatch", None if failure == "missing_module" else backend)
    with pytest.raises(RuntimeError, match="WASAPI loopback"):
        DeviceAudioGetter(None, 1, use_loopback=True)
    microphone.assert_not_called()


@pytest.mark.parametrize("loopback", [False, True])
def test_capture_selects_device_zero(monkeypatch, loopback):
    from stream_translator_gpt.audio_getter import DeviceAudioGetter

    lookup = Mock(return_value={"name": "device zero"})
    if loopback:
        monkeypatch.setattr(sys, "platform", "win32")
        audio = SimpleNamespace(get_device_info_by_index=lookup)
        monkeypatch.setitem(sys.modules, "pyaudiowpatch", SimpleNamespace(PyAudio=lambda: audio))
    else:
        sd = SimpleNamespace(default=SimpleNamespace(device=[4, 2]), query_devices=lookup)
        monkeypatch.setitem(sys.modules, "sounddevice", sd)
    getter = DeviceAudioGetter(0, 1, use_loopback=loopback)
    lookup.assert_called_once_with(0)
    assert getter.device_index == 0


@pytest.mark.parametrize("explicit", [False, True])
def test_remote_client_reuse_and_key_rotation(monkeypatch, explicit):
    from stream_translator_gpt.audio_transcriber import ApiKeyPool, RemoteOpenaiTranscriber

    clients = [Mock(), Mock()]
    for client in clients:
        client.audio.transcriptions.create.return_value.text = "sample"
    openai = Mock(side_effect=clients)
    http = Mock()
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=openai))
    monkeypatch.setitem(sys.modules, "httpx", SimpleNamespace(Client=http))
    monkeypatch.setenv("OPENAI_API_KEY", "env")
    monkeypatch.setattr(ApiKeyPool, "openai_api_key_list", ["first", "first", "second"], raising=False)
    monkeypatch.setattr(ApiKeyPool, "openai_api_key_index", 0, raising=False)
    kwargs = {"api_key": "fixed"} if explicit else {}
    transcriber = RemoteOpenaiTranscriber("whisper-1", "ja", **kwargs)
    openai.assert_not_called()
    for _ in range(3):
        assert transcriber.transcribe(np.zeros(16, dtype=np.float32), "prompt") == ("sample", None)
    keys = [call.kwargs["api_key"] for call in openai.call_args_list]
    assert keys == (["fixed"] if explicit else ["first", "second"])
    assert http.call_count == len(keys)
    if not explicit:
        clients[0].close.assert_called_once()
    transcriber.close()
    transcriber.close()
    clients[len(keys) - 1].close.assert_called_once()


@pytest.mark.parametrize("threshold,expected", [(0.012, 0.012), (0.0, 0.0), (None, 0.005)])
@pytest.mark.parametrize("quantization,expected_quantization", [(None, "4bit"), ("bnb_8bit", "bnb_8bit")])
def test_qwen_preload_options(monkeypatch, threshold, expected, quantization, expected_quantization):
    from stream_translator_gpt import asr_preload

    constructor = Mock()
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace())
    monkeypatch.setattr(asr_preload, "resolve_qwen3_preload_runtime_options", lambda *_: ("cuda", "float16"))
    monkeypatch.setattr(asr_preload, "Qwen3ASRTranscriber", constructor)
    config = asr_preload.build_asr_config({
        "use_qwen3_asr": True, "qwen3_load_in_4bit": True,
        "qwen3_asr_quantization": quantization, "qwen3_rms_threshold": threshold,
    })
    asr_preload.create_transcriber(config)
    assert constructor.call_args.kwargs["quantization"] == expected_quantization
    assert constructor.call_args.kwargs["rms_threshold"] == expected


@pytest.mark.parametrize("language,qwen,expected", [
    ("ja", True, 1.5), ("Japanese", True, 1.5), ("JA", True, 1.5),
    ("en", True, 0.0), (None, True, 0.0), ("Japanese", False, 0.0),
])
def test_qwen_japanese_slicer_target(monkeypatch, language, qwen, expected):
    from stream_translator_gpt import pipeline_runner

    slicer = Mock()
    monkeypatch.setattr(pipeline_runner, "AudioSlicer", slicer)
    monkeypatch.setattr(pipeline_runner, "build_audio_preprocessor", Mock())
    pipeline_runner.create_slicer({"use_qwen3_asr": qwen, "language": language})
    assert slicer.call_args.kwargs["native_short_segment_target"] == expected
