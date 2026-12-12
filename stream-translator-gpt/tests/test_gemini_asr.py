import base64
import json
import queue
from types import SimpleNamespace

import httpx
import numpy as np
import pytest

from stream_translator_gpt import audio_transcriber as asr
from stream_translator_gpt.common import TranslationTask


@pytest.fixture
def fake(monkeypatch):
    state = SimpleNamespace(text="  こんにちは。  ", calls=[], clients=[], status=200, error=None)

    def handle(request):
        body = json.loads(request.content)
        key = request.headers["x-goog-api-key"]
        state.calls.append((key, body, str(request.url)))
        if state.error:
            raise state.error
        if state.status != 200:
            detail = key + "\nproblem " + body["input"][0]["data"] + "!" * 300
            return httpx.Response(state.status, json={"error": {"message": detail}})
        return httpx.Response(200, json={"steps": [
            {"type": "user_input", "content": [{"type": "text", "text": "ignore"}]},
            {"type": "model_output", "content": [{"type": "text", "text": state.text},
                                                 {"type": "audio", "text": "ignore"}]},
            {"type": "model_output", "content": [{"type": "text", "text": getattr(state, "suffix", "")}]},
        ]})

    real_client = httpx.Client

    def client(**options):
        state.clients.append(options)
        return real_client(transport=httpx.MockTransport(handle), timeout=options["timeout"])

    monkeypatch.setattr(httpx, "Client", client)
    return state


AUDIO = np.zeros(16000, dtype=np.float32)


@pytest.mark.parametrize("language, code", [
    ("ja", "ja-JP"), ("zh", "cmn-Hans-CN"), ("ko", "ko-KR"), ("en", "en-US"),
    ("yue", "yue-Hant-HK"), ("auto", None), ("fr", "fr"), ("de", "de"),
    ("zh-cn", "cmn-Hans-CN"), ("zh-hans", "cmn-Hans-CN"), ("zh-hant", "cmn-Hant-TW"), ("", None),
])
def test_language_and_default_model(fake, language, code):
    engine = asr.GeminiTranscriber(language=language, api_key="test")
    assert engine.transcribe(AUDIO) == ("こんにちは。", None)
    request = fake.calls[0][1]
    assert request["model"] == "gemini-transcribe-1"
    assert fake.calls[0][2] == "https://generativelanguage.googleapis.com/v1beta/interactions"
    expected = {"language_codes": [code]} if code else {}
    assert request["generation_config"] == {"transcription_config": expected}


def test_request_and_rotation(fake):
    model = "gemini-3.5-transcribe"
    terms = [f"term {i}" for i in range(105)]
    terms[0] = "A、B,C"
    prompt = "manual, prompt"
    vocabulary = json.dumps([terms[0], *terms])
    engine = asr.GeminiTranscriber(model=model, vocabulary=vocabulary, api_key=" first, ,second ",
                                   proxy="http://proxy", base_url="https://example.test")
    audio = AUDIO.copy()
    audio[:2] = [-2, 2]
    for _ in range(3):
        assert engine.transcribe(audio, prompt) == ("こんにちは。", None)
    assert [key for key, _, _ in fake.calls] == ["first", "second", "first"]
    assert fake.clients == [dict(timeout=15, proxy="http://proxy")]
    assert fake.calls[0][2] == "https://example.test/v1beta/interactions"
    request = fake.calls[0][1]
    assert request["model"] == model
    part, = request["input"]
    assert part["type"] == "audio" and part["mime_type"] == "audio/wav"
    wav = base64.b64decode(part["data"], validate=True)
    assert wav.startswith(b"RIFF") and wav[8:12] == b"WAVE"
    assert int.from_bytes(wav[20:22], "little") == 1
    assert int.from_bytes(wav[34:36], "little") == 16
    assert np.frombuffer(wav[44:48], dtype="<i2").tolist() == [-32767, 32767]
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
    assert fake.calls[0][1]["generation_config"]["transcription_config"] == {}


def test_traditional_conversion(fake, monkeypatch):
    fake.text, fake.suffix = "简", "体"
    seen = []
    monkeypatch.setattr(asr, "normalize_chinese_script",
                        lambda text, lang: seen.append((text, lang)) or "繁體")
    engine = asr.GeminiTranscriber(language="zh-tw", api_key="test", vocabulary="a,b\nabc")
    incoming, outgoing = queue.SimpleQueue(), queue.SimpleQueue()
    incoming.put(TranslationTask(AUDIO, (0, 1)))
    incoming.put(None)
    engine.loop(incoming, outgoing)
    assert fake.calls[0][1]["generation_config"]["transcription_config"] == {
        "language_codes": ["cmn-Hant-TW"], "custom_vocabulary": ["a,b", "abc"]}
    assert seen == [("简体", "zh-tw")]
    assert outgoing.get_nowait().transcript == "繁體"


def test_errors_are_throttled_by_class(fake, capsys, monkeypatch):
    engine = asr.GeminiTranscriber(api_key="private-key")
    now = 0
    monkeypatch.setattr(asr.time, "monotonic", lambda: now)
    for now in (0, 29, 30, 60):
        for fake.status in (400, 401, 403, 404, 429, 503):
            assert engine.transcribe(AUDIO) == ("", None)
        for fake.error in (httpx.ReadTimeout("private-key"), httpx.ConnectError("private-key")):
            assert engine.transcribe(AUDIO) == ("", None)
        fake.error = None
    assert len(fake.calls) == 32
    output = capsys.readouterr().out
    assert output.count("[ERROR]") == 6
    assert output.count("[WARNING]") == 9
    for message in ("金鑰無效", "找不到模型 gemini-transcribe-1", "HTTP 400",
                    "HTTP 503", "ReadTimeout", "ConnectError"):
        assert output.count(message) == 2
    assert output.count("429") == 3
    assert output.count("problem") == 6
    assert len(output.splitlines()) == 15
    assert "private-key" not in output and "UklG" not in output and "!" * 201 not in output


def test_classify_reads_list_wrapped_error_from_interactions_endpoint():
    import httpx
    from stream_translator_gpt import gemini_asr
    body = [{"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.",
                       "status": "INVALID_ARGUMENT", "details": [{"reason": "API_KEY_INVALID"}]}}]
    error = gemini_asr.classify(httpx.Response(400, json=body), "gemini-transcribe-1", "secret-key", "QUFBQQ==")
    assert error.category == "key"
    assert "secret-key" not in str(error)


def test_bare_host_base_url_gets_api_version():
    from stream_translator_gpt import gemini_asr
    assert gemini_asr.normalize_base("https://generativelanguage.googleapis.com/") == gemini_asr.DEFAULT_BASE
    assert gemini_asr.normalize_base("https://gw.example.com/google/v1beta") == "https://gw.example.com/google/v1beta"
