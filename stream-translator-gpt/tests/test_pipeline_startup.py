import logging
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from stream_translator_gpt import main, pipeline_runner as runner, startup


@pytest.mark.parametrize("debug", [False, True])
def test_engine_logging_prefixes_once(monkeypatch, capsys, debug):
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", logging.INFO)
    monkeypatch.setenv("STREAM_TRANSLATOR_LOG_LEVEL", "DEBUG" if debug else "INFO")
    monkeypatch.setenv("STREAM_TRANSLATOR_REQUEST_LOG", "1")
    startup.configure_logging()
    startup.configure_logging()
    logger = logging.getLogger("stream_translator_gpt.sherpa_onnx_transcriber")
    logging.info("third party")
    logging.getLogger("sdk").warning("third party")
    logging.debug("third party")
    assert not capsys.readouterr().err
    for level in (10, 20, 30, 40, 50):
        logger.log(level, "event")
    levels = ["DEBUG", "INFO", "WARNING", "ERROR", "ERROR"]
    assert capsys.readouterr().err.splitlines() == [
        f"[{name}] event" for name in (levels if debug else levels[1:])
    ]


@pytest.mark.parametrize("suffix", ["/v1beta", "/v1/", ""])
def test_entry_points_share_component_options(monkeypatch, capsys, suffix):
    from stream_translator_gpt import asr_preload, llm_translator
    for module in (main, runner):
        monkeypatch.setattr(module, "configure_utf8_stdio", lambda: None)
        monkeypatch.setattr(module, "configure_logging", lambda **_: None)
    monkeypatch.setattr(main, "_watch_backend_stop", lambda *_: None)
    monkeypatch.setattr(runner.ApiKeyPool, "init", lambda **_: None)
    monkeypatch.setattr(runner, "build_audio_preprocessor", lambda **_: None)
    workers = Mock()
    workers.start.return_value.is_alive.return_value = False
    monkeypatch.setattr(runner, "PipelineWorkers", lambda: workers)
    monkeypatch.setattr(main.shutil, "which", lambda _: "ffmpeg")
    monkeypatch.setenv("OPENAI_BASE_URL", "")
    monkeypatch.setattr(main.signal, "signal", lambda *_: None)
    calls = []

    def constructor(name):
        def create(**kwargs):
            calls.append((name, kwargs))
            if name == "SherpaOnnxTranscriber":
                return SimpleNamespace(loop=None, model_id=kwargs["model"], num_threads=4)
            return SimpleNamespace(loop=None, native_short_segment_wait=0, **kwargs)
        return create

    for name in ("AudioSlicer", "LocalFileAudioGetter", "ResultExporter", "SubtitleSegmenter"):
        monkeypatch.setattr(runner, name, constructor(name))
    monkeypatch.setattr(asr_preload, "SherpaOnnxTranscriber", constructor("SherpaOnnxTranscriber"))
    clients = []
    init = llm_translator.LLMClient.__init__

    def capture(self, **kwargs):
        init(self, **kwargs)
        clients.append((self, kwargs))

    monkeypatch.setattr(llm_translator.LLMClient, "__init__", capture)
    monkeypatch.setattr(runner.ApiKeyPool, "use_google_api", lambda: None)
    sdk = Mock()
    sdk.Client.side_effect = StopIteration
    monkeypatch.setitem(sys.modules, "google", SimpleNamespace(genai=sdk))
    monkeypatch.setitem(sys.modules, "google.genai", sdk)
    base = "https://generativelanguage.googleapis.com"
    argv = ["translator", "a.wav", "--use_qwen3_asr", "--asr_compute_backend", "cpu",
            "--qwen3_asr_model", "local model", "--language", "ja",
            "--translation_prompt", "PRIVATE", "--google_api_key", "PRIVATE",
            "--translation_provider", "gemini", "--google_base_url", base + suffix,
            "--openai_base_url", "https://example.org/v1", "--vad_every_n_frames", "3",
            "--translation_max_concurrency", "2"]
    parsed = {}
    direct = main.main

    def record_options(url, **options):
        parsed.update(options)
        return direct(url, **options)

    monkeypatch.setattr(main, "main", record_options)
    results = []
    for flags in ([], ["--preload_asr_model"], None):
        calls.clear()
        if flags is None:
            config = asr_preload.build_asr_config(parsed)
            asr = asr_preload.create_transcriber(asr_preload.resolve_preload_config(config))
            runner.run_inprocess_pipeline("a.wav", parsed, asr)
        else:
            monkeypatch.setattr(sys, "argv", argv + flags)
            main.cli()
        client, kwargs = clients.pop()
        with pytest.raises(StopIteration):
            client._translate_by_gemini(None)
        assert sdk.Client.call_args.kwargs["http_options"]["base_url"] == base
        output = capsys.readouterr()
        assert output.out.splitlines().count("__ST_ASR_READY__") == 1
        assert "PRIVATE" not in output.err
        assert "[WARNING]" in output.err
        info, = [line for line in output.err.splitlines() if "slicing_mode=" in line]
        assert "slicing_mode=omnivad_native" in info
        assert "vad_every_n_frames=3" not in info
        assert "vad_every_n_frames" in info.split("ignored=")[1]
        for field in ("threads=4", "provider=gemini", "model=local model", "max_concurrency=2", "retry=False",
                      "model=", "slicer=", "translator=", "source="):
            assert field in info
        results.append((list(calls), kwargs))
    assert results[0] == results[1] == results[2]
    assert len(results[0][0]) == 5
    assert dict(calls)["SherpaOnnxTranscriber"]["language"] == "ja"


def test_legacy_static_silence_ignores_native_settings():
    options = dict(runner.PIPELINE_DEFAULTS, slicing_mode="legacy", omnivad_threshold=0.6,
                   disable_dynamic_no_speech_threshold=True)
    active, ignored = startup.slicing_summary(options, SimpleNamespace()).split("ignored=")
    assert "vad_threshold=0.35" in active
    assert "omnivad_threshold" not in active
    assert "target_audio_length" not in active
    assert set(ignored.split(",")) == {"omnivad_threshold", "target_audio_length"}


def test_direct_dtype_alias():
    assert main._asr_config(dict(use_qwen3_asr=True, qwen3_dtype="float32")).qwen3_asr_dtype == "float32"


def test_native_desktop_defaults(capsys):
    options = dict(runner.PIPELINE_DEFAULTS, vad_every_n_frames=2)
    assert "vad_every_n_frames" in startup.slicing_summary(options, SimpleNamespace()).split("ignored=")[1]
    assert not capsys.readouterr().err

def test_gemini_base_url_with_explicit_target_language():
    from stream_translator_gpt.llm_translator import LLMClient
    client = LLMClient(llm_type=LLMClient.LLM_TYPE.GEMINI, model="gemini-2.5-flash-lite", prompt="translate",
                       history_size=0, proxy=None, use_json_result=False,
                       gemini_base_url="https://generativelanguage.googleapis.com/v1beta",
                       translation_target_language="Traditional Chinese")
    assert client.gemini_base_url == "https://generativelanguage.googleapis.com"


def test_direct_sensevoice_none_uses_sensevoice_default():
    config = main._asr_config(dict(use_sensevoice_asr=True, sensevoice_model=None, model="turbo"))
    assert config.sensevoice_model == "iic/SenseVoiceSmall"


@pytest.mark.parametrize(("legacy", "current", "expected"), [
    ("https://legacy.example/v1", "https://current.example/v1", "https://legacy.example/v1"),
    (None, "https://current.example/v1", "https://current.example/v1"),
    ("https://legacy.example/v1", None, "https://legacy.example/v1"),
])
def test_direct_openai_base_url_precedence(monkeypatch, legacy, current, expected):
    monkeypatch.setattr(runner, "configure_utf8_stdio", lambda: None)
    monkeypatch.setattr(runner, "configure_logging", lambda: None)
    monkeypatch.setattr(runner.ApiKeyPool, "init", lambda **_: None)
    monkeypatch.setenv("OPENAI_BASE_URL", "")

    def load_asr(options):
        assert options["gpt_base_url"] == expected
        raise RuntimeError("stop after checking options")

    with pytest.raises(RuntimeError, match="stop after checking options"):
        runner.run_inprocess_pipeline(
            "audio.wav", {"gpt_base_url": legacy, "openai_base_url": current},
            None, load_asr=load_asr,
        )
