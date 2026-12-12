import base64
import sys
from types import ModuleType, SimpleNamespace

import numpy as np
import pytest

from stream_translator_gpt import audio_transcriber as asr


@pytest.fixture
def fake(monkeypatch):
    state = SimpleNamespace(text="  こんにちは。  ", calls=[], clients=[], error=None)

    def client(api_key, http_options):
        def create(**kwargs):
            state.calls.append((api_key, kwargs))
            if state.error:
                raise state.error
            return SimpleNamespace(output_text=state.text)

        state.clients.append((api_key, http_options))
        return SimpleNamespace(interactions=SimpleNamespace(create=create))

    google = ModuleType("google")
    google.genai = ModuleType("google.genai")
    google.genai.Client = client
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.genai", google.genai)
    return state


AUDIO = np.zeros(16000, dtype=np.int16)


@pytest.mark.parametrize("language, code", [
    ("ja", "ja-JP"), ("zh", "cmn-Hans-CN"), ("ko", "ko-KR"), ("en", "en-US"),
    ("yue", "yue-Hant-HK"), ("auto", None), ("fr", None), ("", None),
])
def test_language_and_default_model(fake, language, code):
    engine = asr.GeminiTranscriber(language=language, api_key="test")
    assert engine.transcribe(AUDIO) == ("こんにちは。", None)
    request = fake.calls[0][1]
    assert request["model"] == "gemini-transcribe-1"
    expected = {"language_codes": [code]} if code else {}
    assert request["generation_config"] == {"transcription_config": expected}


def test_request_and_rotation(fake):
    model = "gemini-3.5-transcribe"
    terms = [f"term {i}" for i in range(105)]
    prompt = "  term 0, , term 0、" + ", ".join(terms)
    engine = asr.GeminiTranscriber(model=model, api_key=" first, ,second ",
                                   proxy="http://proxy", base_url="https://example.test")
    for _ in range(3):
        assert engine.transcribe(AUDIO, prompt) == ("こんにちは。", None)
    assert [key for key, _ in fake.calls] == ["first", "second", "first"]
    assert len(fake.clients) == 2
    assert fake.clients[0][1] == dict(timeout=15000, base_url="https://example.test",
                                      client_args={"proxy": "http://proxy"})
    request = fake.calls[0][1]
    assert request["model"] == model
    part, = request["input"]
    assert part["type"] == "audio" and part["mime_type"] == "audio/wav"
    wav = base64.b64decode(part["data"], validate=True)
    assert wav.startswith(b"RIFF") and wav[8:12] == b"WAVE"
    assert int.from_bytes(wav[22:24], "little") == 1
    assert int.from_bytes(wav[24:28], "little") == 16000
    assert request["generation_config"] == {
        "transcription_config": {"custom_vocabulary": terms[:100]}
    }


@pytest.mark.parametrize("text, expected", [
    (None, ""), ("   ", ""), (" …！？", ""), ("♪…", ""), ("[音楽] (笑) ♪", ""),
    ("春子, 夏子, 秋子", "春子, 夏子, 秋子"), ("[音楽] はい", "[音楽] はい"),
])
def test_guard(fake, text, expected):
    fake.text = text
    engine = asr.GeminiTranscriber(api_key="test")
    assert engine.transcribe(AUDIO, "春子, 夏子, 秋子") == (expected, None)


def test_missing_interactions(fake, capsys, monkeypatch):
    monkeypatch.setattr(sys.modules["google.genai"], "Client", SimpleNamespace)
    engine = asr.GeminiTranscriber(api_key="private-key")
    for _ in range(2):
        assert engine.transcribe(AUDIO) == ("", None)
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert output.count("[ERROR]") == 1
    assert "Gemini 雲端 ASR 需要較新的 google-genai 套件" in output
    assert "private-key" not in output


def test_sdk_text_parts(fake, monkeypatch):
    parts = [SimpleNamespace(type="text", text="こんにちは。")]
    interactions = SimpleNamespace(create=lambda **kwargs: SimpleNamespace(outputs=parts))
    monkeypatch.setattr(sys.modules["google.genai"], "Client",
                        lambda **kwargs: SimpleNamespace(interactions=interactions))
    assert asr.GeminiTranscriber(api_key="test").transcribe(AUDIO) == ("こんにちは。", None)


def test_failure_and_quota(fake, capsys, monkeypatch):
    engine = asr.GeminiTranscriber(api_key="private-key")
    fake.error = RuntimeError("private-key RIFF")
    assert engine.transcribe(AUDIO) == ("", None)
    fake.error = RuntimeError("429 quota private-key RIFF")
    for now in (0, 29, 30):
        monkeypatch.setattr(asr.time, "monotonic", lambda: now)
        assert engine.transcribe(AUDIO) == ("", None)
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert output.count("[WARNING]") == 3
    assert "private-key" not in output and "RIFF" not in output
