from backend.core.config_manager import ConfigManager
from backend.core.runtime_profiles import get_asr_capabilities, get_runtime_capabilities
from backend.core.runtime_status import build_runtime_status
from backend.core.asr_model_capabilities import (
    coerce_model_language,
    list_asr_model_capabilities,
)


def _config_for(profile: str) -> dict:
    return {
        "runtime": {
            "profile": profile,
            "device_policy": "auto_discrete",
            "allow_integrated_gpu": False,
        },
        "input": {
            "audio_source": "url",
            "url": "",
        },
        "audio_slicing_vad": {},
        "transcription": {
            "backend": "sensevoice",
            "model": "base",
            "language": "auto",
            "use_openai_transcription_api": False,
            "use_qwen3_asr": False,
            "use_sensevoice_asr": True,
            "sensevoice_model": "iic/SenseVoiceSmall",
        },
        "translation": {
            "backend": "none",
        },
        "output_notification": {},
        "general": {},
    }


def _manager() -> ConfigManager:
    return ConfigManager.__new__(ConfigManager)


def test_packaged_cpu_profile_is_locked_in_config_and_status(monkeypatch, tmp_path):
    monkeypatch.setenv("STREAM_TRANSLATOR_PACKAGED_PROFILE", "cpu")
    config_path = tmp_path / "config.yaml"
    config_path.write_text("runtime:\n  profile: cuda\n  device_policy: auto_discrete\n", encoding="utf-8")

    manager = ConfigManager(config_path)
    assert manager.get_config()["runtime"]["profile"] == "cpu"
    updated = manager.update_config({"runtime": {"profile": "rocm", "device_policy": "auto_any"}})
    assert updated["runtime"]["profile"] == "cpu"
    assert updated["runtime"]["device_policy"] == "cpu"
    assert updated["transcription"]["asr_compute_backend"] == "cpu"

    status = build_runtime_status(updated, devices=[])
    assert status["profile_locked"] is True
    assert status["packaged_profile"] == "cpu"
    assert status["profile"] == "cpu"
    assert status["effective_asr_compute_backend"] == "cpu"


def test_cuda_package_can_select_cpu_sherpa_capabilities(monkeypatch):
    monkeypatch.setenv("STREAM_TRANSLATOR_PACKAGED_PROFILE", "cuda")
    config = _config_for("cuda")
    config["transcription"].update({
        "asr_compute_backend": "cpu",
        "backend": "parakeet-ctc-ja",
        "use_sensevoice_asr": False,
        "use_nemo_asr": True,
        "nemo_asr_model": "nvidia/parakeet-tdt-0.6b-v3",
    })

    args = _manager().to_main_args(config)
    status = build_runtime_status(config, devices=[])

    assert args["runtime_profile"] == "cuda"
    assert args["asr_compute_backend"] == "cpu"
    assert args["model"] == "nvidia/parakeet-tdt-0.6b-v3"
    assert status["profile"] == "cuda"
    assert status["effective_asr_compute_backend"] == "cpu"
    assert status["asr_capabilities"]["profile"] == "cpu"
    assert "nvidia/parakeet-tdt-0.6b-v3" in status["asr_capabilities"]["parakeet_model_ids"]
    assert get_asr_capabilities("rocm", "cpu").profile == "cpu"


def test_sensevoice_is_profile_aware():
    cuda = get_runtime_capabilities("cuda")
    cpu = get_runtime_capabilities("cpu")
    rocm = get_runtime_capabilities("rocm")

    assert "sensevoice" in cuda.local_asr_engines
    assert "sensevoice" in cpu.local_asr_engines
    assert "sensevoice" in rocm.local_asr_engines
    assert cuda.sensevoice_status == "compatibility"
    assert cpu.sensevoice_status == "official"
    assert rocm.sensevoice_status == "experimental"
    assert cuda.sensevoice_model_ids == ("iic/SenseVoiceSmall",)


def test_nvidia_parakeet_uses_sherpa_only_in_cpu_profile():
    cuda = get_runtime_capabilities("cuda")
    cpu = get_runtime_capabilities("cpu")
    rocm = get_runtime_capabilities("rocm")

    assert "parakeet-ctc-ja" in cuda.local_asr_engines
    assert "parakeet-ctc-ja" in cpu.local_asr_engines
    assert "parakeet-ctc-ja" not in rocm.local_asr_engines
    assert cuda.parakeet_status == "experimental"
    assert cpu.parakeet_status == "official"
    assert rocm.parakeet_status == "disabled"
    assert cuda.parakeet_model_ids == (
        "nvidia/parakeet-tdt-0.6b-v3",
    )
    assert cpu.parakeet_model_ids == (
        "nvidia/parakeet-tdt-0.6b-v3",
        "oboroge0/Haas-ja-v1.0-onnx-quantized",
        "CohereLabs/cohere-transcribe-2.0",
        "CohereLabs/cohere-transcribe-2.0-nano",
    )


def test_cohere_capabilities():
    capabilities = {entry["model_id"]: entry for entry in list_asr_model_capabilities()}
    for model in ("CohereLabs/cohere-transcribe-2.0", "CohereLabs/cohere-transcribe-2.0-nano"):
        entry = capabilities[model]
        assert entry["supported_languages"] == "ar de el en es fr it ja ko nl pl pt vi zh".split()
        assert entry["default_language"] == "ja"
        assert not entry["supports_context"]
        assert not entry["supports_auto_language"]
        assert entry["emits_punctuation"]


def test_asr_model_capabilities_distinguish_fixed_and_multilingual_models():
    capabilities = {
        item["model_id"]: item for item in list_asr_model_capabilities()
    }

    assert capabilities["nvidia/parakeet-tdt-0.6b-v3"]["language_mode"] == "multilingual"
    assert capabilities["nvidia/parakeet-tdt-0.6b-v3"]["default_language"] == "auto"
    assert len(capabilities["nvidia/parakeet-tdt-0.6b-v3"]["supported_languages"]) == 25


def test_model_language_is_coerced_by_backend():
    assert coerce_model_language("nvidia/parakeet-tdt-0.6b-v3", "ja") == "auto"


def test_legacy_qwen3_ja_config_migrates_to_large_model():
    config = _config_for("cuda")
    config["transcription"].update({
        "backend": "qwen3-asr",
        "use_sensevoice_asr": False,
        "use_qwen3_asr": True,
        "qwen3_asr_model": "neosophie/Qwen3-ASR-1.7B-JA",
    })

    args = _manager().to_main_args(config)

    assert args["model"] == "Qwen/Qwen3-ASR-1.7B"


def test_sensevoice_config_maps_to_cli_args_for_cuda():
    args = _manager().to_main_args(_config_for("cuda"))

    assert args["model"] == "iic/SenseVoiceSmall"
    assert args["use_sensevoice_asr"] is True
    assert args["use_qwen3_asr"] is False
    assert args["sensevoice_model"] == "iic/SenseVoiceSmall"
    assert args["sensevoice_device"] == "auto"
    assert args["preload_asr_model"] is True
    assert args["keep_asr_loaded"] is False


def test_parakeet_v3_config_maps_to_cli_args_for_cuda():
    config = _config_for("cuda")
    config["transcription"].update({
        "backend": "parakeet-ctc-ja",
        "use_sensevoice_asr": False,
        "use_nemo_asr": True,
        "nemo_asr_model": "nvidia/parakeet-tdt-0.6b-v3",
        "nemo_asr_dtype": "bfloat16",
        "language": "ja",
    })

    args = _manager().to_main_args(config)

    assert args["model"] == "nvidia/parakeet-tdt-0.6b-v3"
    assert args["use_nemo_asr"] is True
    assert args["use_qwen3_asr"] is False
    assert args["use_sensevoice_asr"] is False
    assert args["nemo_asr_model"] == "nvidia/parakeet-tdt-0.6b-v3"
    assert args["nemo_asr_device"] == "auto"
    assert args["nemo_asr_decoding"] == "tdt"
    assert args["language"] == "auto"
    assert args["nemo_asr_dtype"] == "bfloat16"
    assert args["preload_asr_model"] is True
    assert args["keep_asr_loaded"] is False


def test_nvidia_parakeet_en_migrates_to_v3():
    config = _config_for("cuda")
    config["transcription"].update({
        "backend": "parakeet-ctc-ja",
        "use_sensevoice_asr": False,
        "use_nemo_asr": True,
        "nemo_asr_model": "nvidia/parakeet-tdt_ctc-1.1b",
        "language": "ja",
    })

    args = _manager().to_main_args(config)

    assert args["model"] == "nvidia/parakeet-tdt-0.6b-v3"
    assert args["language"] == "auto"


def test_cpu_parakeet_coerces_legacy_model_to_sherpa_model():
    config = _config_for("cpu")
    config["transcription"].update({
        "backend": "parakeet-ctc-ja",
        "use_sensevoice_asr": False,
        "use_nemo_asr": True,
        "nemo_asr_model": "grider-transwithai/parakeet-ctc-1.1b-ja",
    })

    args = _manager().to_main_args(config)

    assert args["use_nemo_asr"] is True
    assert args["use_qwen3_asr"] is False
    assert args["model"] == "oboroge0/Haas-ja-v1.0-onnx-quantized"


def test_sensevoice_model_id_overrides_stale_backend():
    config = _config_for("cuda")
    config["transcription"].update({
        "backend": "qwen3-asr",
        "model": "iic/SenseVoiceSmall",
        "use_sensevoice_asr": False,
    })

    args = _manager().to_main_args(config)

    assert args["model"] == "iic/SenseVoiceSmall"
    assert args["use_sensevoice_asr"] is True
    assert "use_faster_whisper" not in args


def test_conflicting_asr_flags_are_normalized_to_one_backend():
    config = _config_for("cuda")
    config["transcription"].update({
        "backend": "qwen3-asr",
        "use_qwen3_asr": True,
        "use_sensevoice_asr": True,
        "use_nemo_asr": True,
        "qwen3_asr_model": "Qwen/Qwen3-ASR-1.7B",
        "nemo_asr_model": "grider-transwithai/parakeet-ctc-1.1b-ja",
    })

    args = _manager().to_main_args(config)

    enabled_flags = [
        args["use_openai_transcription_api"],
        args["use_qwen3_asr"],
        args["use_sensevoice_asr"],
        args["use_nemo_asr"],
    ]
    assert enabled_flags.count(True) == 1
    assert args["use_sensevoice_asr"] is True
    assert args["model"] == "iic/SenseVoiceSmall"


def test_sensevoice_config_forces_cpu_device_on_cpu_profile():
    args = _manager().to_main_args(_config_for("cpu"))

    assert args["use_sensevoice_asr"] is True
    assert args["sensevoice_device"] == "cpu"


def test_unsupported_faster_whisper_still_falls_back_to_qwen_on_rocm():
    config = _config_for("rocm")
    config["transcription"].update({
        "backend": "faster-whisper",
        "use_faster_whisper": True,
        "use_sensevoice_asr": False,
    })

    args = _manager().to_main_args(config)

    assert args["use_qwen3_asr"] is True
    assert args["use_sensevoice_asr"] is False


def test_native_slicing_uses_omnivad_max_audio_length():
    config = _config_for("cuda")
    config["audio_slicing_vad"] = {
        "slicing_mode": "omnivad_native",
        "max_audio_length": 6.0,
        "omnivad_max_audio_length": 12.0,
    }

    assert _manager().to_main_args(config)["max_audio_length"] == 12.0


def test_live_audio_settings_map_to_runtime_args():
    config = _config_for("cuda")
    config["input"]["device_recording_interval"] = 0.1
    config["audio_slicing_vad"] = {
        # Legacy slicing uses max_audio_length; the default native mode uses omnivad_max_audio_length.
        "slicing_mode": "legacy",
        "min_audio_length": 0.7,
        "target_audio_length": 3.0,
        "max_audio_length": 6.0,
        "continuous_no_speech_threshold": 0.5,
        "disable_dynamic_no_speech_threshold": True,
        "prefix_retention_length": 0.25,
        "vad_enabled": False,
        "vad_threshold": 0.35,
        "disable_dynamic_vad_threshold": True,
        "vad_every_n_frames": 3,
        "vad_backend": "silero",
        "firered_vad_model_path": "",
    }

    args = _manager().to_main_args(config)

    assert args["device_recording_interval"] == 0.1
    assert args["min_audio_length"] == 0.7
    assert args["target_audio_length"] == 3.0
    assert args["max_audio_length"] == 6.0
    assert args["continuous_no_speech_threshold"] == 0.5
    assert args["disable_dynamic_no_speech_threshold"] is True
    assert args["prefix_retention_length"] == 0.25
    assert args["disable_vad"] is True
    assert args["vad_threshold"] == 0.35
    assert args["disable_dynamic_vad_threshold"] is True
    assert args["vad_every_n_frames"] == 3
    assert args["vad_backend"] == "silero"


def test_translation_backend_selects_provider_without_api_key_heuristics():
    config = _config_for("cuda")
    config["general"] = {
        "openai_api_key": "openai-key",
        "google_api_key": "google-key",
    }
    config["translation"] = {
        "backend": "custom:local-hymt",
        "translation_prompt": "翻譯為繁體中文",
        "translation_model_family": "hy_mt2",
        "translation_output_format": "text",
        "translation_max_concurrency": 1,
        "translation_max_output_tokens": 128,
        "paired_subtitle_mode": True,
        "custom_models": [{
            "name": "local-hymt",
            "model_name": "localllm",
            "base_url": "http://127.0.0.1:8080",
            "api_key": "local",
        }],
    }

    args = _manager().to_main_args(config)

    assert args["translation_provider"] == "openai_compatible"
    assert args["translation_model_family"] == "hy_mt2"
    assert args["translation_output_format"] == "text"
    assert args["translation_max_concurrency"] == 1
    assert args["translation_max_output_tokens"] == 128
    assert args["disable_paired_subtitle_mode"] is False
    assert args["disable_asr_overlap_deduplication"] is False
    assert args["disable_subtitle_assembler"] is False
    assert args["subtitle_assembler_wait_ms"] == 400
    assert args["google_api_key"] == "google-key"


def test_cloud_api_keys_are_scoped_by_feature_and_provider():
    config = _config_for("cuda")
    config["transcription"].update({
        "use_openai_transcription_api": True,
        "openai_api_key": "asr-openai-key",
    })
    config["translation"].update({
        "backend": "gemini",
        "openai_api_key": "translation-openai-key",
        "google_api_key": "translation-google-key",
    })

    args = _manager().to_main_args(config)

    assert args["openai_transcription_api_key"] == "asr-openai-key"
    assert args["openai_api_key"] == "translation-openai-key"
    assert args["google_api_key"] == "translation-google-key"


def test_legacy_general_cloud_keys_are_migrated_to_scoped_fields():
    manager = _manager()
    config = _config_for("cuda")
    config["general"].update({
        "openai_api_key": "legacy-openai-key",
        "google_api_key": "legacy-google-key",
    })

    migrated, changed = manager._migrate_legacy_config(config)

    assert changed is True
    assert "openai_api_key" not in migrated["general"]
    assert "google_api_key" not in migrated["general"]
    assert migrated["transcription"]["openai_api_key"] == "legacy-openai-key"
    assert migrated["translation"]["openai_api_key"] == "legacy-openai-key"
    assert migrated["translation"]["google_api_key"] == "legacy-google-key"


def test_migrated_command_reprobes_stale_runtime_capabilities(monkeypatch):
    from backend.core import translator as translator_module
    from backend.core.translator import TranslationContext

    config = _config_for("cuda")
    config["transcription"].update(
        {
            "backend": "fun-asr-nano",
            "use_qwen3_asr": False,
            "use_sensevoice_asr": False,
            "use_fun_asr": True,
            "fun_asr_model": "FunAudioLLM/Fun-ASR-Nano-2512",
        }
    )
    args = _manager().to_main_args(config)
    probes = iter(
        (
            frozenset({"model", "language"}),
            frozenset({
                "model", "language", "use_qwen3_asr", "use_fun_asr", "fun_asr_model", "fun_asr_device",
                "use_faster_whisper", "use_simul_streaming",
            }),
        )
    )

    monkeypatch.setattr(
        translator_module,
        "_get_supported_cli_args",
        type(
            "Probe",
            (),
            {
                "__call__": staticmethod(lambda *_, refresh=False: next(probes)),
            },
        )(),
    )
    monkeypatch.setattr(
        translator_module,
        "_resolve_profile_python",
        lambda *_: "python",
    )

    args.update(use_fun_asr=True, fun_asr_model="old", fun_asr_device="cpu",
                use_faster_whisper=True, use_simul_streaming=True)
    command = TranslationContext(args, "migration")._build_command()

    assert "--use_qwen3_asr" in command
    assert not {"--use_fun_asr", "--fun_asr_model", "--fun_asr_device",
                "--use_faster_whisper", "--use_simul_streaming"}.intersection(command)
    assert command[command.index("--model") + 1] == "Qwen/Qwen3-ASR-0.6B"


def test_runtime_command_prioritizes_workspace_translator_source(tmp_path):
    from backend.core import translator as translator_module

    (tmp_path / "stream-translator-gpt").mkdir()

    command = translator_module._build_source_python_command("python", str(tmp_path))

    assert command[:2] == ["python", "-c"]
    assert repr(str(tmp_path / "stream-translator-gpt")) in command[2]


def test_packaged_gpu_profile_selects_isolated_cpu_asr_sidecar(monkeypatch, tmp_path):
    from backend.core import translator as translator_module

    packaged_exe = tmp_path / "Stream Translator.exe"
    packaged_exe.touch()
    gpu_python = tmp_path / "_runtime" / "python.exe"
    cpu_python = tmp_path / "_runtime_cpu_asr" / "python.exe"
    gpu_python.parent.mkdir()
    cpu_python.parent.mkdir()
    gpu_python.touch()
    cpu_python.touch()

    monkeypatch.setattr(translator_module.sys, "frozen", True, raising=False)
    monkeypatch.setattr(translator_module.sys, "executable", str(packaged_exe))

    assert translator_module._resolve_profile_python("cuda", "gpu") == str(gpu_python)
    assert translator_module._resolve_profile_python("cuda", "cpu") == str(cpu_python)
    assert translator_module._resolve_profile_python("rocm", "cpu") == str(cpu_python)
    assert translator_module._resolve_profile_python("cpu", "cpu") == str(gpu_python)


def test_haas_status_uses_compute_backend_capabilities(monkeypatch):
    model = "oboroge0/Haas-ja-v1.0-onnx-quantized"
    for profile in ("cuda", "rocm"):
        monkeypatch.setenv("STREAM_TRANSLATOR_PACKAGED_PROFILE", profile)
        config = _config_for(profile)
        config["transcription"]["asr_compute_backend"] = "cpu"
        status = build_runtime_status(config, devices=[])
        assert model in status["asr_capabilities"]["parakeet_model_ids"]
        assert model not in status["capabilities"]["parakeet_model_ids"]
        config["transcription"]["asr_compute_backend"] = "gpu"
        status = build_runtime_status(config, devices=[])
        assert model not in status["asr_capabilities"]["parakeet_model_ids"]
