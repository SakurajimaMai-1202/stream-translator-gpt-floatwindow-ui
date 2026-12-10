import pytest


pytest.importorskip("scipy")
pytest.importorskip("torch")

from stream_translator_gpt.asr_preload import build_asr_config, resolve_preload_config
from stream_translator_gpt.audio_transcriber import (
    FunASRNanoTranscriber,
    NemoASRTranscriber,
    _resolve_modelscope_repo_path,
)


class _FakeProps:
    def __init__(self, total_memory, arch=None):
        self.total_memory = total_memory
        self.gcnArchName = arch


class _FakeCuda:
    def __init__(self, devices):
        self.devices = devices

    def device_count(self):
        return len(self.devices)

    def get_device_name(self, index):
        return self.devices[index]["name"]

    def get_device_properties(self, index):
        return _FakeProps(self.devices[index].get("memory", 0), self.devices[index].get("arch"))

    def get_arch_list(self):
        arches = []
        for device in self.devices:
            arches.extend(device.get("supported_arches", []))
        return arches


class _FakeTorch:
    def __init__(self, devices):
        self.cuda = _FakeCuda(devices)


def test_build_asr_config_selects_sensevoice_backend():
    config = build_asr_config({
        "use_sensevoice_asr": True,
        "sensevoice_model": "iic/SenseVoiceSmall",
        "sensevoice_device": "auto",
        "language": "zh-tw",
    })

    assert config.backend == "sensevoice"
    assert config.model is None
    assert config.sensevoice_model == "iic/SenseVoiceSmall"
    assert config.sensevoice_device == "auto"
    assert "sensevoice" in config.label()


def test_sensevoice_preload_resolves_cpu_profile(monkeypatch):
    fake_torch = _FakeTorch([
        {"name": "NVIDIA GeForce RTX 4070", "memory": 12 * 1024 * 1024 * 1024},
    ])
    monkeypatch.setitem(__import__("sys").modules, "torch", fake_torch)
    config = build_asr_config({
        "use_sensevoice_asr": True,
        "sensevoice_model": "iic/SenseVoiceSmall",
        "sensevoice_device": "auto",
        "runtime_profile": "cpu",
    })

    resolved = resolve_preload_config(config)

    assert resolved.sensevoice_device == "cpu"


def test_sensevoice_preload_skips_unsupported_rocm_igpu(monkeypatch):
    fake_torch = _FakeTorch([
        {
            "name": "AMD Radeon(TM) Graphics",
            "memory": 2 * 1024 * 1024 * 1024,
            "arch": "gfx1036",
            "supported_arches": ["gfx1036", "gfx1201"],
        },
        {
            "name": "AMD Radeon RX 9070 XT",
            "memory": 16 * 1024 * 1024 * 1024,
            "arch": "gfx1201",
            "supported_arches": ["gfx1036", "gfx1201"],
        },
    ])
    monkeypatch.setitem(__import__("sys").modules, "torch", fake_torch)
    config = build_asr_config({
        "use_sensevoice_asr": True,
        "sensevoice_model": "iic/SenseVoiceSmall",
        "sensevoice_device": "auto",
        "runtime_profile": "rocm",
        "runtime_device_policy": "auto_discrete",
    })

    resolved = resolve_preload_config(config)

    assert resolved.sensevoice_device == "cuda:1"


def test_sensevoice_modelscope_repo_prefers_portable_local_cache(monkeypatch, tmp_path):
    cache_root = tmp_path / "modelscope"
    local_model = cache_root / "models" / "iic" / "SenseVoiceSmall"
    local_model.mkdir(parents=True)
    monkeypatch.setenv("MODELSCOPE_CACHE", str(cache_root))

    assert _resolve_modelscope_repo_path("iic/SenseVoiceSmall") == str(local_model.resolve())


def test_sensevoice_modelscope_repo_keeps_repo_id_when_cache_missing(monkeypatch, tmp_path):
    monkeypatch.setenv("MODELSCOPE_CACHE", str(tmp_path / "modelscope"))
    monkeypatch.chdir(tmp_path)

    assert _resolve_modelscope_repo_path("iic/SenseVoiceSmall") == "iic/SenseVoiceSmall"


def test_parakeet_legacy_model_uses_hf_nemo_file(tmp_path):
    local_model = tmp_path / "parakeet-ja.nemo"
    local_model.write_bytes(b"fake nemo")

    assert NemoASRTranscriber.DEFAULT_MODEL == "nvidia/parakeet-tdt_ctc-0.6b-ja"
    assert NemoASRTranscriber.LEGACY_MODEL == "grider-transwithai/parakeet-ctc-1.1b-ja"
    assert NemoASRTranscriber.DEFAULT_HF_FILENAME == "parakeet-ja.nemo"
    assert NemoASRTranscriber._resolve_nemo_model_path(str(local_model)) == local_model


def test_parakeet_official_models_use_nemo_from_pretrained():
    assert NemoASRTranscriber._resolve_nemo_model_path(
        "nvidia/parakeet-tdt_ctc-0.6b-ja"
    ) is None
    assert NemoASRTranscriber._resolve_nemo_model_path(
        "nvidia/parakeet-tdt_ctc-1.1b"
    ) is None


def test_parakeet_decoder_selects_tdt_or_ctc_head():
    calls = []

    class _Model:
        def change_decoding_strategy(self, **kwargs):
            calls.append(kwargs)

    transcriber = NemoASRTranscriber.__new__(NemoASRTranscriber)
    transcriber.model_id = "nvidia/parakeet-tdt_ctc-0.6b-ja"
    transcriber.model = _Model()
    transcriber.decoding = "tdt"
    transcriber.torch_dtype = None
    transcriber._configure_decoder()
    transcriber.decoding = "ctc"
    transcriber._configure_decoder()

    assert calls == [
        {"decoder_type": "rnnt", "verbose": False},
        {"decoder_type": "ctc", "verbose": False},
    ]


def test_legacy_parakeet_is_forced_to_ctc():
    assert NemoASRTranscriber._normalize_decoding(
        "tdt", NemoASRTranscriber.LEGACY_MODEL
    ) == "ctc"


def test_parakeet_low_precision_disables_graphs_without_mutating_model_config():
    # omegaconf 隨 NeMo 安裝，只存在於 CUDA Parakeet profile
    OmegaConf = pytest.importorskip("omegaconf").OmegaConf
    from types import SimpleNamespace

    calls = []
    config = OmegaConf.create({
        'strategy': 'greedy_batch',
        'greedy': {'use_cuda_graph_decoder': True, 'max_symbols': 10},
    })
    transcriber = NemoASRTranscriber.__new__(NemoASRTranscriber)
    transcriber.model_id = NemoASRTranscriber.DEFAULT_MODEL
    transcriber.decoding = 'tdt'
    transcriber.model = SimpleNamespace(
        cfg=SimpleNamespace(decoding=config),
        change_decoding_strategy=lambda **kwargs: calls.append(kwargs),
    )
    for dtype in ('bf16', 'fp16'):
        transcriber.torch_dtype = dtype
        transcriber._configure_decoder()
        actual = calls[-1]['decoding_cfg']
        assert actual.greedy.use_cuda_graph_decoder is False
        assert actual.greedy.max_symbols == 10
        assert actual.strategy == 'greedy_batch'
        assert config.greedy.use_cuda_graph_decoder is True

    transcriber.decoding = 'ctc'
    transcriber._configure_decoder()
    assert calls[-1] == {'decoder_type': 'ctc', 'verbose': False}


def test_legacy_parakeet_skips_hybrid_decoder_selection():
    class _LegacyCTCModel:
        def change_decoding_strategy(self, decoding_cfg=None, verbose=True):
            raise AssertionError("legacy CTC decoder is already configured")

    transcriber = NemoASRTranscriber.__new__(NemoASRTranscriber)
    transcriber.model_id = NemoASRTranscriber.LEGACY_MODEL
    transcriber.model = _LegacyCTCModel()
    transcriber.decoding = "ctc"

    transcriber._configure_decoder()


def test_fun_asr_standard_and_mlt_language_scopes():
    assert FunASRNanoTranscriber._normalize_fun_asr_language(
        "ja", "FunAudioLLM/Fun-ASR-Nano-2512"
    ) == "日文"
    assert FunASRNanoTranscriber._normalize_fun_asr_language(
        "fil", "FunAudioLLM/Fun-ASR-MLT-Nano-2512"
    ) == "菲律宾语"
    with pytest.raises(ValueError, match="does not support"):
        FunASRNanoTranscriber._normalize_fun_asr_language(
            "de", "FunAudioLLM/Fun-ASR-Nano-2512"
        )


def test_parakeet_ctc_ja_dtype_prefers_bfloat16_when_supported():
    class _Cuda:
        @staticmethod
        def is_bf16_supported():
            return True

    class _Torch:
        cuda = _Cuda()
        bfloat16 = "bf16"
        float16 = "fp16"

    assert NemoASRTranscriber._resolve_dtype(_Torch, "bfloat16", "cuda:0") == ("bfloat16", "bf16")
    assert NemoASRTranscriber._resolve_dtype(_Torch, "auto", "cuda:0") == ("bfloat16", "bf16")


def test_parakeet_ctc_ja_dtype_falls_back_to_float16_without_bfloat16():
    class _Cuda:
        @staticmethod
        def is_bf16_supported():
            return False

    class _Torch:
        cuda = _Cuda()
        bfloat16 = "bf16"
        float16 = "fp16"

    assert NemoASRTranscriber._resolve_dtype(_Torch, "bfloat16", "cuda:0") == ("float16", "fp16")
    assert NemoASRTranscriber._resolve_dtype(_Torch, "float32", "cuda:0") == ("float32", None)


def test_fun_asr_hotwords_are_the_configured_prompt_not_the_previous_line():
    import numpy as np
    transcriber = FunASRNanoTranscriber.__new__(FunASRNanoTranscriber)
    transcriber.language = "日文"
    transcriber.transcription_initial_prompt = "マシュマロ, チェキ"
    calls = []
    transcriber._quiet_call = lambda fn, **kwargs: calls.append(kwargs) or []
    transcriber.model = type("Model", (), {"generate": None})()
    transcriber._extract_text = lambda result: ""
    # The loop passes the configured prompt plus the previous transcript.
    transcriber.transcribe(np.zeros(1600, dtype=np.float32), initial_prompt="マシュマロ, チェキ, 前の文です、続き")
    assert calls[0]["hotwords"] == ["マシュマロ", "チェキ"]

    transcriber.transcription_initial_prompt = " マシュマロ 、 チェキ， 衣装 , ウィッグ "
    transcriber.transcribe(np.zeros(1600, dtype=np.float32), initial_prompt="前の文です、続き")
    assert calls[1]["hotwords"] == ["マシュマロ", "チェキ", "衣装", "ウィッグ"]


@pytest.mark.parametrize("model,quantization", [
    ("CohereLabs/cohere-transcribe-2.0", "int8"),
    ("CohereLabs/cohere-transcribe-2.0-nano", "int8"),
    ("oboroge0/Haas-ja-v1.0-onnx-quantized", "quantized"),
    ("nvidia/parakeet-tdt-0.6b-v3", "int8"),
])
def test_cpu_preload_quantization_label(model, quantization):
    config = build_asr_config({"use_nemo_asr": True, "nemo_asr_model": model,
                               "asr_compute_backend": "cpu"})
    assert config.label() == f"sherpa-onnx: {model} (cpu, {quantization})"
