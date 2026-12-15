from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from stream_translator_gpt.sherpa_onnx_models import (
    QWEN3_LEGACY_DECODER_MIN_BYTES,
    SHERPA_CPU_MODELS,
    resolve_sherpa_model_dir,
)
from stream_translator_gpt.sherpa_onnx_transcriber import (
    SherpaOnnxTranscriber,
    is_foreign_for_japanese,
)


class _FakeStream:
    def __init__(self):
        self.result = SimpleNamespace(text=" CPUの文字起こし ", tokens=[1, 2])
        self.waveform = None

    def accept_waveform(self, sample_rate, samples):
        self.waveform = (sample_rate, samples)


class _FakeRecognizer:
    calls = []

    def __init__(self, config=None, **kwargs):
        self.calls.append(("constructor", config, kwargs))

    @classmethod
    def _factory(cls, name, **kwargs):
        cls.calls.append((name, kwargs))
        return cls()

    from_cohere_transcribe = classmethod(lambda cls, **kwargs: cls._factory("cohere_transcribe", **kwargs))
    from_transducer = classmethod(lambda cls, **kwargs: cls._factory("transducer", **kwargs))
    from_sense_voice = classmethod(lambda cls, **kwargs: cls._factory("sense_voice", **kwargs))
    from_qwen3_asr = classmethod(lambda cls, **kwargs: cls._factory("qwen3_asr", **kwargs))

    def create_stream(self):
        self.stream = _FakeStream()
        return self.stream

    def decode_stream(self, stream):
        assert stream is self.stream


class _Config:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


FAKE_SHERPA = SimpleNamespace(
    OfflineRecognizer=_FakeRecognizer,
    OfflineModelConfig=_Config,
    OfflineRecognizerConfig=_Config,
    OfflineNemoEncDecCtcModelConfig=_Config,
)


def _materialize(root: Path, model_id: str) -> None:
    spec = SHERPA_CPU_MODELS[model_id]
    for relative in spec.required_paths:
        path = root / spec.bundle / relative
        if Path(relative).suffix:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        else:
            path.mkdir(parents=True, exist_ok=True)


@pytest.mark.parametrize("model_id", SHERPA_CPU_MODELS)
def test_all_cpu_models_build_and_transcribe_with_one_adapter(tmp_path, model_id):
    _materialize(tmp_path, model_id)
    transcriber = SherpaOnnxTranscriber(
        model=model_id, language="ja", model_root=tmp_path, num_threads=2,
        sherpa_module=FAKE_SHERPA, transcription_filters="",
    )
    text, tokens = transcriber.transcribe(np.zeros(1600, dtype=np.float32))
    assert text == "CPUの文字起こし"
    assert tokens == [1, 2]
    assert transcriber.recognizer.stream.waveform[0] == 16000


@pytest.mark.parametrize(("text", "expected"), [
    # Real Japanese usage.
    ("てかさ1個気になるんだけどさ", False),
    ("YouTubeの配信", False),
    ("熱。", False),
    ("講義。", False),
    ("OK", False),
    ("4年半", False),
    ("没収。", False),
    ("郷里", False),
    ("出没注意", False),
    ("VTuber", False),
    ("hololive", False),
    ("YouTube配信開始", False),
    ("wwwwww", False),
    ("草wwwwww", False),
    ("ホロライブ", False),
    # Foreign hallucinations.
    ("One single star, one single star.", True),
    ("Let's go, let's go.", True),
    ("I got it all to us.", True),
    ("Thank you so much", True),
    ("乌拉乌拉，只等你来！", True),
    ("确实，你别", True),
    ("对。", True),
    # Guard boundaries.
    ("", False),
    ("ＡＢＣ ＤＥＦ", True),
    ("ABC DEFｶ", False),
    ("ABC DEF一二三四五六", True),
    ("ABC DEF一二三四五六七", False),
])
def test_is_foreign_for_japanese(text, expected):
    assert is_foreign_for_japanese(text) == expected


@pytest.mark.parametrize(("language", "drops_lyrics"), [
    ("ja", True),
    ("japanese", True),
    ("ja-JP", True),
    ("ja_jp", True),
    ("en", False),
    ("", False),
    (None, False),
    ("auto", False),
])
def test_cpu_transcriber_drops_foreign_output_only_for_japanese(
    tmp_path, monkeypatch, language, drops_lyrics
):
    model_id = "Qwen/Qwen3-ASR-0.6B"
    lyrics = "One single star, one single star."
    _materialize(tmp_path, model_id)
    transcriber = SherpaOnnxTranscriber(
        model=model_id, language=language, model_root=tmp_path, num_threads=2,
        sherpa_module=FAKE_SHERPA, transcription_filters="",
    )
    create_stream = transcriber.recognizer.create_stream

    def create_lyrics_stream():
        stream = create_stream()
        stream.result.text = lyrics
        return stream

    monkeypatch.setattr(transcriber.recognizer, "create_stream", create_lyrics_stream)
    expected = ("", None) if drops_lyrics else (lyrics, [1, 2])
    assert transcriber.transcribe(np.zeros(1600, dtype=np.float32)) == expected


@pytest.mark.parametrize(
    "model_id", [m for m, spec in SHERPA_CPU_MODELS.items() if spec.family != "qwen3_asr"]
)
def test_cpu_transcriber_keeps_english_for_non_qwen3_models(tmp_path, monkeypatch, model_id):
    english = "Thank you so much"
    _materialize(tmp_path, model_id)
    transcriber = SherpaOnnxTranscriber(
        model=model_id, language="ja", model_root=tmp_path, num_threads=2,
        sherpa_module=FAKE_SHERPA, transcription_filters="",
    )
    create_stream = transcriber.recognizer.create_stream

    def create_english_stream():
        stream = create_stream()
        stream.result.text = english
        return stream

    monkeypatch.setattr(transcriber.recognizer, "create_stream", create_english_stream)
    assert transcriber.transcribe(np.zeros(1600, dtype=np.float32)) == (english, [1, 2])


def test_cpu_transcriber_keeps_text_when_tokens_are_partial_utf8(tmp_path, monkeypatch):
    model_id = "CohereLabs/cohere-transcribe-2.0-nano"
    _materialize(tmp_path, model_id)
    transcriber = SherpaOnnxTranscriber(
        model=model_id, language="ja", model_root=tmp_path, num_threads=2,
        sherpa_module=FAKE_SHERPA, transcription_filters="",
    )

    class PartialTokenResult:
        text = " 綺麗にジップ "

        @property
        def tokens(self):
            raise UnicodeDecodeError("utf-8", bytes([0xE7]), 0, 1, "unexpected end of data")

    create_stream = transcriber.recognizer.create_stream

    def create_partial_stream():
        stream = create_stream()
        stream.result = PartialTokenResult()
        return stream

    monkeypatch.setattr(transcriber.recognizer, "create_stream", create_partial_stream)
    assert transcriber.transcribe(np.zeros(1600, dtype=np.float32)) == ("綺麗にジップ", None)


def test_cpu_transcriber_preserves_fullwidth_output_for_japanese(tmp_path, monkeypatch):
    model_id = "Qwen/Qwen3-ASR-0.6B"
    _materialize(tmp_path, model_id)
    transcriber = SherpaOnnxTranscriber(
        model=model_id, language="ja", model_root=tmp_path, num_threads=2,
        sherpa_module=FAKE_SHERPA, transcription_filters="",
    )
    create_stream = transcriber.recognizer.create_stream

    def create_fullwidth_stream():
        stream = create_stream()
        stream.result.text = "ＡＢＣのＤ"
        return stream

    monkeypatch.setattr(transcriber.recognizer, "create_stream", create_fullwidth_stream)
    assert transcriber.transcribe(np.zeros(1600, dtype=np.float32)) == ("ＡＢＣのＤ", [1, 2])


def test_missing_bundle_has_actionable_error(tmp_path):
    with pytest.raises(FileNotFoundError, match="CPU sherpa-onnx model is not installed"):
        resolve_sherpa_model_dir("Qwen/Qwen3-ASR-0.6B", tmp_path)


@pytest.mark.parametrize(("engine_options", "expected_model"), [
    ({"use_qwen3_asr": True, "qwen3_asr_model": "Qwen/Qwen3-ASR-0.6B"}, "Qwen/Qwen3-ASR-0.6B"),
    ({"use_sensevoice_asr": True, "sensevoice_model": "iic/SenseVoiceSmall"}, "iic/SenseVoiceSmall"),
    ({"use_nemo_asr": True, "nemo_asr_model": "oboroge0/Haas-ja-v1.0-onnx-quantized"}, "oboroge0/Haas-ja-v1.0-onnx-quantized"),
    ({"use_nemo_asr": True, "nemo_asr_model": "CohereLabs/cohere-transcribe-2.0"}, "CohereLabs/cohere-transcribe-2.0"),
    ({"use_nemo_asr": True, "nemo_asr_model": "CohereLabs/cohere-transcribe-2.0-nano"}, "CohereLabs/cohere-transcribe-2.0-nano"),
    ({"use_nemo_asr": True, "nemo_asr_model": "nvidia/parakeet-tdt-0.6b-v3"}, "nvidia/parakeet-tdt-0.6b-v3"),
])
def test_cpu_preload_routes_each_supported_engine_to_sherpa_without_torch(
    monkeypatch, engine_options, expected_model
):
    from stream_translator_gpt import asr_preload

    captured = {}

    def fake_transcriber(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(asr_preload, "SherpaOnnxTranscriber", fake_transcriber)
    config = asr_preload.build_asr_config({
        **engine_options,
        "runtime_profile": "cpu",
        "asr_compute_backend": "cpu",
    })
    assert asr_preload.resolve_preload_config(config) is config
    asr_preload.create_transcriber(config)
    assert captured["model"] == expected_model


@pytest.mark.parametrize("model_id,filenames,extra", [
    ("oboroge0/Haas-ja-v1.0-onnx-quantized",
     ("encoder.int8.onnx", "decoder.onnx", "joiner.onnx"),
     {"feature_dim": 128, "decoding_method": "greedy_search"}),
    ("nvidia/parakeet-tdt-0.6b-v3",
     ("encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx"), {}),
])
def test_transducer_exact_factory_arguments(tmp_path, model_id, filenames, extra):
    _materialize(tmp_path, model_id)
    _FakeRecognizer.calls.clear()
    transcriber = SherpaOnnxTranscriber(model=model_id, model_root=tmp_path,
        num_threads=2, sherpa_module=FAKE_SHERPA, transcription_filters="")
    expected = dict(zip(("encoder", "decoder", "joiner"),
                        (str(transcriber.model_dir / name) for name in filenames)))
    expected.update(tokens=str(transcriber.model_dir / "tokens.txt"),
                    model_type="nemo_transducer", num_threads=2, provider="cpu", debug=False, **extra)
    assert _FakeRecognizer.calls[0] == ("transducer", expected)


def test_haas_legacy_resolution_and_encoder_preference(tmp_path):
    model_id = "oboroge0/Haas-ja-v1.0-onnx-quantized"
    _materialize(tmp_path, model_id)
    model_dir = tmp_path / SHERPA_CPU_MODELS[model_id].bundle
    fast_encoder = model_dir / "encoder.int8.onnx"
    fast_encoder.unlink()
    legacy_encoder = model_dir / "encoder.quantized.onnx"
    legacy_encoder.touch()
    with pytest.raises(FileNotFoundError, match=r"encoder\.data"):
        resolve_sherpa_model_dir(model_id, tmp_path)
    (model_dir / "encoder.data").touch()
    assert resolve_sherpa_model_dir(model_id, tmp_path) == model_dir.resolve()

    for encoder in (legacy_encoder, fast_encoder):
        encoder.touch()
        _FakeRecognizer.calls.clear()
        SherpaOnnxTranscriber(model=model_id, model_root=tmp_path, num_threads=2,
                             sherpa_module=FAKE_SHERPA, transcription_filters="")
        assert _FakeRecognizer.calls[0][1]["encoder"] == str(encoder.resolve())


def test_haas_cannot_reach_nemo():
    from stream_translator_gpt.audio_transcriber import NemoASRTranscriber
    with pytest.raises(ValueError, match="Unsupported NVIDIA Parakeet model"):
        NemoASRTranscriber(model="oboroge0/Haas-ja-v1.0-onnx-quantized", transcription_filters="")


@pytest.mark.parametrize("model_id", ["Qwen/Qwen3-ASR-0.6B", "Qwen/Qwen3-ASR-1.7B"])
def test_qwen3_resolution_requires_complete_external_decoder_layout(tmp_path, model_id):
    _materialize(tmp_path, model_id)
    folder = tmp_path / SHERPA_CPU_MODELS[model_id].bundle
    assert resolve_sherpa_model_dir(model_id, tmp_path) == folder.resolve()

    vocab = folder / "tokenizer/vocab.json"
    vocab.unlink()
    with pytest.raises(FileNotFoundError, match="vocab.json"):
        resolve_sherpa_model_dir(model_id, tmp_path)
    vocab.mkdir()
    with pytest.raises(FileNotFoundError, match="vocab.json"):
        resolve_sherpa_model_dir(model_id, tmp_path)

    vocab.rmdir()
    vocab.touch()
    (folder / "decoder.int8.onnx.data").unlink()
    with pytest.raises(FileNotFoundError, match="decoder.int8.onnx.data"):
        resolve_sherpa_model_dir(model_id, tmp_path)

    vocab.unlink()
    with (folder / "decoder.int8.onnx").open("wb") as decoder:
        decoder.truncate(QWEN3_LEGACY_DECODER_MIN_BYTES)
    assert resolve_sherpa_model_dir(model_id, tmp_path) == folder.resolve()
    (folder / "decoder.int8.onnx").unlink()
    with pytest.raises(FileNotFoundError, match="decoder.int8.onnx"):
        resolve_sherpa_model_dir(model_id, tmp_path)


@pytest.mark.parametrize("model_id", [
    "oboroge0/Haas-ja-v1.0-onnx-quantized",
    "CohereLabs/cohere-transcribe-2.0", "CohereLabs/cohere-transcribe-2.0-nano",
    "Qwen/Qwen3-ASR-0.6B", "Qwen/Qwen3-ASR-1.7B",
])
def test_pinned_model_has_no_archive_url(model_id):
    spec = SHERPA_CPU_MODELS[model_id]
    for attr in ("archive_name", "download_url"):
        with pytest.raises(ValueError, match="pinned individual"):
            getattr(spec, attr)


def test_cohere_requires_runtime_with_cohere_factory(tmp_path):
    model_id = "CohereLabs/cohere-transcribe-2.0-nano"
    _materialize(tmp_path, model_id)
    old_sherpa = SimpleNamespace(OfflineRecognizer=SimpleNamespace())

    with pytest.raises(RuntimeError, match=r"sherpa-onnx >= 2\.0.*重新安裝 CPU ASR Runtime"):
        SherpaOnnxTranscriber(model=model_id, language="ja", model_root=tmp_path,
                             num_threads=2, sherpa_module=old_sherpa, transcription_filters="")


@pytest.mark.parametrize("model_id", ["CohereLabs/cohere-transcribe-2.0", "CohereLabs/cohere-transcribe-2.0-nano"])
@pytest.mark.parametrize("language,expected", [
    ("ja-JP", "ja"), ("japanese", "ja"), ("pt_BR", "pt"), ("de", "de"),
    ("auto", "ja"), ("", "ja"), ("ru", "ja"),
])
def test_cohere_exact_factory_arguments(tmp_path, caplog, model_id, language, expected):
    _materialize(tmp_path, model_id)
    _FakeRecognizer.calls.clear()
    transcriber = SherpaOnnxTranscriber(model=model_id, language=language, model_root=tmp_path,
        num_threads=2, sherpa_module=FAKE_SHERPA, transcription_filters="")
    directory = transcriber.model_dir
    assert _FakeRecognizer.calls[0] == ("cohere_transcribe", dict(
        encoder=str(directory / "encoder.onnx"), decoder=str(directory / "decoder.onnx"),
        tokens=str(directory / "tokens.txt"), language=expected, num_threads=2, provider="cpu", debug=False,
    ))
    assert caplog.text.count("Unsupported Cohere language") == int(language in ("auto", "", "ru"))
