import csv
import ctypes
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from backend.core.config_manager import ConfigManager
from backend.core import hardware_detector
from backend.core.translator import _extract_latency_metrics, _parse_structured_subtitle_event


APP_DIR = Path(__file__).resolve().parents[2]
SETTINGS_VIEW = APP_DIR / "frontend" / "src" / "views" / "SettingsView.vue"
SETTINGS_COMPONENTS = APP_DIR / "frontend" / "src" / "components" / "settings"
EXAMPLE_CONFIG = APP_DIR / "config.example.yaml"
TRANSLATOR_SOURCE = APP_DIR / "backend" / "core" / "translator.py"
RUNTIME_MAIN_SOURCE = APP_DIR.parent / "stream-translator-gpt" / "stream_translator_gpt" / "main.py"
LIVE_AUDIO_KEYS = {
    "min_audio_length",
    "max_audio_length",
    "target_audio_length",
    "continuous_no_speech_threshold",
    "disable_dynamic_no_speech_threshold",
    "prefix_retention_length",
    "vad_enabled",
    "vad_threshold",
    "disable_dynamic_vad_threshold",
    "vad_every_n_frames",
    "vad_backend",
    "firered_vad_model_path",
    "slicing_mode",
    "omnivad_threshold",
    "omnivad_max_audio_length",
    "omnivad_adaptive_cut_enabled",
    "omnivad_adaptive_cut_max_audio_length",
    "omnivad_adaptive_cut_depth_db",
    "omnivad_smooth_window_size",
    "omnivad_pad_start_frame",
    "omnivad_min_speech_frame",
    "omnivad_max_speech_frame",
    "omnivad_min_silence_frame",
    "audio_preprocess_enabled",
    "audio_agc_max_gain_db",
    "audio_highpass_enabled",
}
REMOVED_AUDIO_KEYS = {
    "chunk_gap_threshold",
    "vad_neg_threshold",
    "vad_min_speech_duration_ms",
    "vad_min_silence_duration_ms",
    "vad_window_size_samples",
    "vad_speech_pad_ms",
    "realtime_processing",
}


def _settings_source():
    sources = [SETTINGS_VIEW, *sorted(SETTINGS_COMPONENTS.glob("*.vue"))]
    return "\n".join(source.read_text(encoding="utf-8") for source in sources)


@pytest.mark.parametrize("profile", ["cuda", "cpu", "rocm"])
@pytest.mark.parametrize("expected", [0, 99])
@pytest.mark.parametrize("packaged", [True, False])
def test_new_config_gpu_layers_follow_hardware(tmp_path, monkeypatch, profile, expected, packaged):
    monkeypatch.setattr("backend.core.config_manager.get_packaged_runtime_profile", lambda: profile if packaged else None)
    if not packaged:
        monkeypatch.setitem(ConfigManager.DEFAULT_CONFIG["runtime"], "profile", profile)
    monkeypatch.setattr("backend.core.config_manager.default_llama_gpu_layers", lambda: expected)
    config_path = tmp_path / "config.yaml"
    manager = ConfigManager(config_path)
    assert manager.get_config()["llama"]["n_gpu_layers"] == expected
    assert yaml.safe_load(config_path.read_text(encoding="utf-8"))["llama"]["n_gpu_layers"] == expected
    assert ConfigManager.DEFAULT_CONFIG["llama"]["n_gpu_layers"] == 0


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("saved_layers", [0, 12])
def test_cuda_preserves_saved_gpu_layers(tmp_path, monkeypatch, legacy, saved_layers):
    def unexpected_detection():
        pytest.fail("Existing config must not probe or change the GPU default")
    monkeypatch.setattr("backend.core.config_manager.default_llama_gpu_layers", unexpected_detection)
    monkeypatch.setattr("backend.core.config_manager.get_packaged_runtime_profile", lambda: "cuda")
    config_path = tmp_path / "config.yaml"
    saved_path = tmp_path / "data" / "config.yaml" if legacy else config_path
    saved_path.parent.mkdir(parents=True, exist_ok=True)
    saved_path.write_text(yaml.safe_dump({"llama": {"n_gpu_layers": saved_layers}}), encoding="utf-8")
    manager = ConfigManager(config_path)
    assert manager.get_config()["llama"]["n_gpu_layers"] == saved_layers
    assert ConfigManager(config_path).get_config()["llama"]["n_gpu_layers"] == saved_layers


@pytest.mark.parametrize("profile", ["cuda", "cpu", "rocm"])
@pytest.mark.parametrize("expected", [0, 99])
def test_reset_gpu_layers_matches_first_run(tmp_path, monkeypatch, profile, expected):
    monkeypatch.setattr("backend.core.config_manager.default_llama_gpu_layers", lambda: expected)
    monkeypatch.setattr("backend.core.config_manager.get_packaged_runtime_profile", lambda: profile)
    config_path = tmp_path / "config.yaml"
    manager = ConfigManager(config_path)
    manager.update_section("llama", {"n_gpu_layers": 12})
    manager.reset_to_defaults()
    assert manager.get_config()["llama"]["n_gpu_layers"] == expected
    assert ConfigManager(config_path).get_config()["llama"]["n_gpu_layers"] == expected


@pytest.mark.parametrize("integrated, expected", [([False], 99), ([True, False], 99), ([True], 0), ([], 0)])
@pytest.mark.parametrize("detector", ["detect_windows_dxgi_adapters", "detect_nvidia_smi_gpus", "detect_windows_video_controllers"])
def test_default_llama_gpu_layers_lightweight_and_cached(monkeypatch, integrated, expected, detector):
    calls = []
    devices = [hardware_detector.GpuDevice(i, f"Fake GPU {i}", "unknown", "unknown", is_integrated=value)
               for i, value in enumerate(integrated)]
    def detect():
        calls.append(True)
        return devices
    def forbidden():
        pytest.fail("GPU default must not probe Torch or runtime Python")
    for name in ("detect_windows_dxgi_adapters", "detect_nvidia_smi_gpus", "detect_windows_video_controllers"):
        monkeypatch.setattr(hardware_detector, name, detect if name == detector else lambda: [])
    monkeypatch.setattr(hardware_detector, "detect_torch_gpus", forbidden)
    monkeypatch.setattr(hardware_detector, "detect_runtime_python_gpus", forbidden)
    hardware_detector.default_llama_gpu_layers.cache_clear()
    try:
        assert hardware_detector.default_llama_gpu_layers() == expected
        assert hardware_detector.default_llama_gpu_layers() == expected
        assert len(calls) == 1
    finally:
        hardware_detector.default_llama_gpu_layers.cache_clear()


@pytest.mark.parametrize("detector", ["detect_windows_dxgi_adapters", "detect_nvidia_smi_gpus", "detect_windows_video_controllers"])
def test_default_llama_gpu_layers_exception_is_cached_zero(monkeypatch, detector):
    calls = []
    def fail():
        calls.append(True)
        raise RuntimeError("Detection failed")
    for name in ("detect_windows_dxgi_adapters", "detect_nvidia_smi_gpus", "detect_windows_video_controllers"):
        monkeypatch.setattr(hardware_detector, name, fail if name == detector else lambda: [])
    hardware_detector.default_llama_gpu_layers.cache_clear()
    try:
        assert hardware_detector.default_llama_gpu_layers() == 0
        assert hardware_detector.default_llama_gpu_layers() == 0
        assert len(calls) == 1
    finally:
        hardware_detector.default_llama_gpu_layers.cache_clear()


@pytest.mark.parametrize("profile", ["cuda", "cpu", "rocm"])
@pytest.mark.parametrize("expected", [0, 99])
def test_packaged_gpu_default_is_consumed_once(tmp_path, monkeypatch, profile, expected):
    monkeypatch.setattr("backend.core.config_manager.get_packaged_runtime_profile", lambda: profile)
    calls = []
    def detect():
        calls.append(True)
        return expected
    monkeypatch.setattr("backend.core.config_manager.default_llama_gpu_layers", detect)
    config_path = tmp_path / "config.yaml"
    template = yaml.safe_load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    template["llama"]["first_run_gpu_default"] = True
    config_path.write_text(yaml.safe_dump(template), encoding="utf-8")
    manager = ConfigManager(config_path)
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))["llama"]
    assert saved["n_gpu_layers"] == expected
    assert saved["gpu_layers_default_applied"] is True
    assert "first_run_gpu_default" not in saved
    # A subsequent explicit CPU choice must survive another launch.
    manager.update_section("llama", {"n_gpu_layers": 0})
    assert ConfigManager(config_path).get_config()["llama"]["n_gpu_layers"] == 0
    assert calls == [True]


@pytest.mark.parametrize("saved_layers, applied", [(12, False), (0, True)])
def test_packaged_gpu_marker_preserves_user_value(tmp_path, monkeypatch, saved_layers, applied):
    def forbidden():
        pytest.fail("Already chosen GPU layers must not be replaced")
    monkeypatch.setattr("backend.core.config_manager.default_llama_gpu_layers", forbidden)
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"llama": {
        "n_gpu_layers": saved_layers, "first_run_gpu_default": True,
        "gpu_layers_default_applied": applied,
    }}), encoding="utf-8")
    assert ConfigManager(config_path).get_config()["llama"]["n_gpu_layers"] == saved_layers
    assert "first_run_gpu_default" not in yaml.safe_load(config_path.read_text(encoding="utf-8"))["llama"]


def test_packaging_template_has_unique_direct_llama_gpu_layers():
    text = EXAMPLE_CONFIG.read_text(encoding="utf-8")
    sections = re.findall(r"^llama:[ \t]*\n((?:(?:[ \t#].*|)\n)*)", text, re.MULTILINE)
    assert len(sections) == 1
    assert re.findall(r"^  n_gpu_layers:[ \t]*(\d+)[ \t]*(?:#.*)?$", sections[0], re.MULTILINE) == ["0"]


def test_config_changes_survive_new_manager(tmp_path):
    config_path = tmp_path / "config.yaml"
    manager = ConfigManager(config_path)

    manager.update_config({
        "general": {"log_level": "DEBUG"},
        "translation": {"translation_timeout": 37},
        "output": {"output_txt": True},
    })

    reloaded = ConfigManager(config_path).get_config()
    assert reloaded["general"]["log_level"] == "DEBUG"
    assert reloaded["translation"]["translation_timeout"] == 37
    assert reloaded["output"]["output_txt"] is True


def test_audio_vad_defaults_match_recommended_live_settings(tmp_path):
    config = ConfigManager(tmp_path / "config.yaml").get_config()["audio_slicing_vad"]
    assert config == {
        "min_audio_length": 0.7,
        "max_audio_length": 6.0,
        "target_audio_length": 3.0,
        "continuous_no_speech_threshold": 0.5,
        "disable_dynamic_no_speech_threshold": False,
        "vad_threshold": 0.35,
        "disable_dynamic_vad_threshold": False,
        "prefix_retention_length": 0.25,
        "vad_enabled": True,
        "vad_every_n_frames": 2,
        "vad_backend": "firered",
        "firered_vad_model_path": "",
        "slicing_mode": "omnivad_native",
        "omnivad_threshold": 0.35,
        "omnivad_max_audio_length": 10.0,
        "omnivad_adaptive_cut_enabled": True,
        "omnivad_adaptive_cut_max_audio_length": 14,
        "omnivad_adaptive_cut_depth_db": 12,
        "omnivad_smooth_window_size": 5,
        "omnivad_pad_start_frame": 5,
        "omnivad_min_speech_frame": 8,
        "omnivad_max_speech_frame": 2000,
        "omnivad_min_silence_frame": 20,
        "audio_preprocess_enabled": True,
        "audio_agc_max_gain_db": 30.0,
        "audio_highpass_enabled": False,
    }


def test_stale_window_manager_does_not_overwrite_saved_settings(tmp_path):
    config_path = tmp_path / "config.yaml"
    window_manager = ConfigManager(config_path)
    backend_manager = ConfigManager(config_path)

    backend_manager.update_section("translation", {
        "backend": "gemini",
        "target_language": "Japanese",
    })
    main_window_state = {
        "x": 321,
        "y": 123,
        "width": 900,
        "height": 700,
        "maximized": True,
    }
    window_manager.save_window_state("main_window", main_window_state)

    reloaded_manager = ConfigManager(config_path)
    reloaded = reloaded_manager.get_config()
    assert reloaded["translation"]["backend"] == "gemini"
    assert reloaded["translation"]["target_language"] == "Japanese"
    assert reloaded_manager.load_window_state("main_window") == main_window_state


def test_all_settings_view_bindings_exist_in_yaml_and_defaults():
    source = _settings_source()
    paths = sorted(set(re.findall(
        r'v-model(?:\.\w+)*="localConfig\.([^\"]+)"',
        source,
    )))
    resolved_paths = []
    for binding in paths:
        family_binding = re.fullmatch(
            r"translation\[familySettings \+ '(_\w+)'\]", binding,
        )
        if family_binding:
            resolved_paths.extend(
                f"translation.{family}{family_binding.group(1)}"
                for family in ("hy_mt2", "index_translate")
            )
        else:
            resolved_paths.append(binding)

    example = yaml.safe_load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))

    assert len(paths) >= 60
    for dotted_path in resolved_paths:
        for config in (example, ConfigManager.DEFAULT_CONFIG):
            value = config
            for key in dotted_path.split("."):
                assert isinstance(value, dict) and key in value, dotted_path
                value = value[key]


def test_live_audio_defaults_match_example_yaml_and_ui():
    source = _settings_source()
    example = yaml.safe_load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    defaults = ConfigManager.DEFAULT_CONFIG

    assert example["input"]["device_recording_interval"] == 0.1
    assert defaults["input"]["device_recording_interval"] == 0.1
    assert example["audio_slicing_vad"] == defaults["audio_slicing_vad"]
    assert set(example["audio_slicing_vad"]) == LIVE_AUDIO_KEYS

    for key in LIVE_AUDIO_KEYS:
        assert f"localConfig.audio_slicing_vad.{key}" in source
    for key in REMOVED_AUDIO_KEYS:
        assert f"localConfig.audio_slicing_vad.{key}" not in source


def test_vad_controls_are_supported_by_runtime_cli_contract():
    translator_source = TRANSLATOR_SOURCE.read_text(encoding="utf-8")
    runtime_source = RUNTIME_MAIN_SOURCE.read_text(encoding="utf-8")

    for flag in ("disable_vad", "vad_every_n_frames"):
        assert f"'{flag}'" in translator_source
        assert f"'--{flag}'" in runtime_source

    assert "disable_vad=disable_vad" in runtime_source
    assert "vad_every_n_frames=vad_every_n_frames" in runtime_source
    for key, value in {
        "device_recording_interval": "0.1",
        "min_audio_length": "0.7",
        "target_audio_length": "3.0",
        "max_audio_length": "6.0",
        "continuous_no_speech_threshold": "0.5",
        "prefix_retention_length": "0.25",
    }.items():
        assert f"kwargs.get('{key}', {value})" in runtime_source


def test_adaptive_and_idle_defaults_legacy_load_and_args(tmp_path):
    path = tmp_path / "config.yaml"
    old = json.loads(json.dumps(ConfigManager.DEFAULT_CONFIG))
    defaults = {
        "omnivad_adaptive_cut_enabled": True,
        "omnivad_adaptive_cut_max_audio_length": 14,
        "omnivad_adaptive_cut_depth_db": 12,
    }
    for key, value in defaults.items():
        assert old["audio_slicing_vad"].pop(key) == value
    assert old["translation"].pop("subtitle_assembler_skip_idle_wait") is True
    path.write_text(yaml.safe_dump(old), encoding="utf-8")
    manager = ConfigManager(path)
    config = manager.get_config()
    for source in (old, config):
        args = manager.to_main_args(source)
        assert {key: args[key] for key in defaults} == defaults
        assert args["disable_subtitle_assembler_skip_idle_wait"] is False
    assert config["translation"]["subtitle_assembler_skip_idle_wait"] is True
    assert {key: config["audio_slicing_vad"][key] for key in defaults} == defaults
    config["audio_slicing_vad"].update(omnivad_adaptive_cut_enabled=True,
                                       omnivad_adaptive_cut_max_audio_length=18,
                                       omnivad_adaptive_cut_depth_db=16)
    config["translation"]["subtitle_assembler_skip_idle_wait"] = False
    args = manager.to_main_args(config)
    assert args["disable_subtitle_assembler_skip_idle_wait"] is True
    assert args["omnivad_adaptive_cut_enabled"] is True
    assert args["omnivad_adaptive_cut_max_audio_length"] == 18
    assert args["omnivad_adaptive_cut_depth_db"] == 16


@pytest.mark.parametrize("saved,expected", [
    ({}, True),
    ({"omnivad_max_audio_length": 14.0}, False),
    ({"omnivad_max_audio_length": 15.0, "omnivad_adaptive_cut_max_audio_length": 20}, True),
    ({"omnivad_adaptive_cut_depth_db": 30}, False),
    ({"slicing_mode": "legacy"}, False),
    ({"omnivad_max_audio_length": True}, False),
    ({"omnivad_adaptive_cut_enabled": False}, False),
    ({"omnivad_max_audio_length": 20.0, "omnivad_adaptive_cut_enabled": True}, True),
])
def test_adaptive_default_for_configs_saved_without_it(tmp_path, saved, expected):
    path = tmp_path / "config.yaml"
    old = json.loads(json.dumps(ConfigManager.DEFAULT_CONFIG))
    old["audio_slicing_vad"].pop("omnivad_adaptive_cut_enabled")
    old["audio_slicing_vad"].update(saved)
    path.write_text(yaml.safe_dump(old), encoding="utf-8")
    manager = ConfigManager(path)
    config = manager.get_config()
    assert config["audio_slicing_vad"]["omnivad_adaptive_cut_enabled"] is expected
    assert manager.to_main_args(config)["omnivad_adaptive_cut_enabled"] is expected
    if "omnivad_adaptive_cut_enabled" not in saved:
        assert manager.to_main_args(old)["omnivad_adaptive_cut_enabled"] is expected


@pytest.mark.parametrize("cap,depth,valid", [
    (10, 12, False), (9, 12, False), (30.1, 12, False), (10.1, 6, True),
    (30, 24, True), (14, 5.9, False), (14, 24.1, False),
])
def test_adaptive_ranges(cap, depth, valid):
    audio = dict(ConfigManager.DEFAULT_CONFIG["audio_slicing_vad"], omnivad_adaptive_cut_enabled=True,
                 omnivad_adaptive_cut_max_audio_length=cap, omnivad_adaptive_cut_depth_db=depth)
    if valid:
        ConfigManager._validate_audio_lengths(audio)
    else:
        with pytest.raises(ValueError):
            ConfigManager._validate_audio_lengths(audio)
    ConfigManager._validate_audio_lengths(dict(audio, omnivad_adaptive_cut_enabled=False))
    ConfigManager._validate_audio_lengths(dict(audio, slicing_mode="legacy"))


def test_adaptive_frontend_validation():
    frontend = APP_DIR / "frontend"
    if not (frontend / "node_modules/typescript").exists():
        pytest.skip("未安裝前端 TypeScript 套件")
    subprocess.run(["node", "-e", """
        const ts = require('typescript');
        const source = require('fs').readFileSync('src/composables/settings/audioSlicingValidation.ts', 'utf8');
        const api = {};
        new Function('exports', ts.transpile(source, {module: ts.ModuleKind.CommonJS}))(api);
        const check = (cap, depth, enabled = true) => api.validateAudioSlicing({
            slicing_mode: 'omnivad_native', vad_enabled: true, omnivad_max_audio_length: 10,
            omnivad_adaptive_cut_enabled: enabled, omnivad_adaptive_cut_max_audio_length: cap,
            omnivad_adaptive_cut_depth_db: depth,
        });
        const assert = require('node:assert/strict');
        for (const pair of [[10,12], [9,12], [30.1,12], [14,5.9], [14,24.1], ['',12], [14,NaN]])
            assert.ok(check(...pair));
        assert.equal(check(10.1, 6), '');
        assert.equal(check(30, 24), '');
        assert.equal(check(10, 5, false), '');
    """], cwd=frontend, check=True)


def test_native_vad_uses_its_validated_six_second_max_without_changing_legacy():
    manager = ConfigManager.__new__(ConfigManager)
    config = json.loads(json.dumps(ConfigManager.DEFAULT_CONFIG))
    config["audio_slicing_vad"]["max_audio_length"] = 8.0
    config["audio_slicing_vad"]["omnivad_max_audio_length"] = 6.0

    config["audio_slicing_vad"]["slicing_mode"] = "legacy"
    assert manager.to_main_args(config)["max_audio_length"] == 8.0

    config["audio_slicing_vad"]["slicing_mode"] = "omnivad_native"
    assert manager.to_main_args(config)["max_audio_length"] == 6.0


def test_openai_transcription_model_uses_new_key_then_legacy_then_default():
    manager = ConfigManager.__new__(ConfigManager)
    config = json.loads(json.dumps(ConfigManager.DEFAULT_CONFIG))
    config["transcription"].update({
        "backend": "openai-api",
        "openai_transcription_model": "gpt-4o-transcribe",
        "openai_model": "gpt-4o-mini-transcribe",
    })

    assert manager.to_main_args(config)["openai_transcription_model"] == "gpt-4o-transcribe"

    del config["transcription"]["openai_transcription_model"]
    assert manager.to_main_args(config)["openai_transcription_model"] == "gpt-4o-mini-transcribe"

    del config["transcription"]["openai_model"]
    assert manager.to_main_args(config)["openai_transcription_model"] == "whisper-1"


def test_translation_pipeline_controls_are_supported_by_runtime_cli_contract():
    translator_source = TRANSLATOR_SOURCE.read_text(encoding="utf-8")
    runtime_source = RUNTIME_MAIN_SOURCE.read_text(encoding="utf-8")
    flags = {
        "translation_provider",
        "translation_model_family",
        "translation_output_format",
        "translation_max_concurrency",
        "translation_max_output_tokens",
        "translation_glossary_audit_enabled",
        "disable_paired_subtitle_mode",
        "disable_asr_overlap_deduplication",
        "disable_subtitle_assembler",
        "disable_subtitle_assembler_skip_idle_wait",
        "subtitle_assembler_wait_ms",
        "subtitle_assembler_max_duration",
        "subtitle_assembler_gap_threshold",
        "show_latency_log",
        "emit_json_events",
    }

    for flag in flags:
        assert f"'{flag}'" in translator_source
        assert f"'--{flag}'" in runtime_source

    for flag in (
        "slicing_mode", "omnivad_threshold", "omnivad_smooth_window_size",
        "omnivad_pad_start_frame", "omnivad_min_speech_frame",
        "omnivad_max_speech_frame", "omnivad_min_silence_frame",
        "omnivad_adaptive_cut_enabled", "omnivad_adaptive_cut_max_audio_length", "omnivad_adaptive_cut_depth_db",
    ):
        assert f"'{flag}'" in translator_source
        assert f"'--{flag}'" in runtime_source


def test_custom_prompt_keeps_enabled_glossary_and_audit_setting(tmp_path):
    manager = ConfigManager(tmp_path / "config.yaml")
    config = manager.get_config()
    config["translation"].update({
        "enabled": True,
        "use_smart_prompt": False,
        "translation_prompt": "Translate exactly.",
    })
    config["terminology"].update({
        "use_terminology_glossary": True,
        "active_categories": [],
        "translation_glossary_audit_enabled": True,
        "glossary_list": [{"original": "スイちゃん", "translated": "Suisei醬"}],
    })

    args = manager.to_main_args(config)

    assert args["translation_prompt"] == "Translate exactly."
    assert json.loads(args["translation_glossary"]) == {"スイちゃん": "Suisei醬"}
    assert args["translation_glossary_audit_enabled"] is True


def test_write_failure_is_not_reported_as_success(tmp_path, monkeypatch):
    manager = ConfigManager(tmp_path / "config.yaml")

    def fail_replace(_source, _destination):
        raise PermissionError("read-only destination")

    monkeypatch.setattr("backend.core.config_manager.os.replace", fail_replace)

    try:
        manager.update_section("general", {"log_level": "ERROR"})
    except PermissionError as error:
        assert "read-only destination" in str(error)
    else:
        raise AssertionError("write failure must propagate to the API")


def test_migration_write_failure_keeps_successfully_loaded_user_config(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("general:\n  log_level: WARNING\n", encoding="utf-8")

    def fail_save(_self, _config):
        raise PermissionError("temporarily locked")

    monkeypatch.setattr(ConfigManager, "_save", fail_save)
    manager = ConfigManager(config_path)

    assert manager.get_config()["general"]["log_level"] == "WARNING"
    assert manager.get_config()["subtitle_settings"]["showLatency"] is True


def test_atomic_replace_retries_transient_windows_permission_error(tmp_path, monkeypatch):
    manager = ConfigManager(tmp_path / "config.yaml")
    real_replace = os.replace
    calls = 0

    def flaky_replace(source, destination):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise PermissionError("temporarily locked")
        return real_replace(source, destination)

    monkeypatch.setattr("backend.core.config_manager.os.name", "nt")
    monkeypatch.setattr("backend.core.config_manager.os.replace", flaky_replace)
    manager.update_section("general", {"log_level": "ERROR"})

    assert calls == 3
    assert manager.get_config()["general"]["log_level"] == "ERROR"


def test_repeated_config_reads_use_memory_cache(tmp_path, monkeypatch):
    manager = ConfigManager(tmp_path / "config.yaml")
    manager.update_section("general", {"log_level": "DEBUG"})
    first = manager.get_config()

    def fail_disk_read():
        raise AssertionError("unchanged config should not be parsed again")

    monkeypatch.setattr(manager, "_read_current_config", fail_disk_read)
    second = manager.get_config()

    assert second == first


def test_config_cache_refreshes_after_external_write(tmp_path):
    config_path = tmp_path / "config.yaml"
    reader = ConfigManager(config_path)
    writer = ConfigManager(config_path)

    assert reader.get_config()["general"]["log_level"] == "INFO"
    writer.update_section("general", {"log_level": "WARNING"})

    assert reader.get_config()["general"]["log_level"] == "WARNING"


def test_get_config_returns_isolated_snapshot(tmp_path):
    manager = ConfigManager(tmp_path / "config.yaml")
    snapshot = manager.get_config()
    snapshot["general"]["log_level"] = "MUTATED"

    assert manager.get_config()["general"]["log_level"] == "INFO"


def test_subtitle_latency_style_has_independent_color():
    defaults = ConfigManager.DEFAULT_CONFIG["subtitle_settings"]

    assert defaults["showLatency"] is True
    assert defaults["latencyColor"] == "#AAFF00"


def test_subtitle_typing_effect_survives_save_merge_and_import(tmp_path):
    config_path = tmp_path / "config.yaml"
    manager = ConfigManager(config_path)
    assert manager.get_config()["subtitle_settings"]["typingEffect"] is False

    manager.update_section("subtitle_settings", {"typingEffect": True})
    manager.update_section("subtitle_settings", {"fontSize": 34})
    assert ConfigManager(config_path).get_config()["subtitle_settings"]["typingEffect"] is True

    manager.update_section("subtitle_settings", {"typingEffect": False})
    manager.update_section("subtitle_settings", {"fontSize": 36})
    assert ConfigManager(config_path).get_config()["subtitle_settings"]["typingEffect"] is False

    manager.update_section("subtitle_settings", {"typingEffect": True})
    manager.replace_config({"subtitle_settings": {"typingEffect": False}})
    assert ConfigManager(config_path).get_config()["subtitle_settings"]["typingEffect"] is False


def test_local_llm_enabled_resets_on_new_application_session(tmp_path):
    config_path = tmp_path / "config.yaml"
    manager = ConfigManager(config_path)
    manager.update_section("llama", {
        "local_llm_enabled": True,
        "model_path": "D:/models/translation.gguf",
        "server_exe": "D:/llama/llama-server.exe",
        "port": 8081,
    })

    reloaded = ConfigManager(config_path).get_config()

    assert reloaded["llama"]["local_llm_enabled"] is False
    assert reloaded["llama"]["model_path"] == "D:/models/translation.gguf"
    assert reloaded["llama"]["server_exe"] == "D:/llama/llama-server.exe"
    assert reloaded["llama"]["port"] == 8081


def test_subtitle_visibility_defaults_are_enabled_once_then_respect_user_choice(tmp_path):
    manager = ConfigManager(tmp_path / "config.yaml")
    legacy = manager.get_config()
    legacy["subtitle_settings"].update({
        "_visibility_defaults_v2": False,
        "showOriginal": False,
        "showTranslated": False,
        "showTimestamp": False,
        "showLatency": False,
        "autoScroll": False,
    })

    migrated, changed = manager._migrate_legacy_config(legacy)
    assert changed is True
    assert all(migrated["subtitle_settings"][key] for key in (
        "showOriginal", "showTranslated", "showTimestamp", "showLatency", "autoScroll"
    ))

    migrated["subtitle_settings"]["showLatency"] = False
    migrated_again, changed_again = manager._migrate_legacy_config(migrated)
    assert changed_again is False
    assert migrated_again["subtitle_settings"]["showLatency"] is False



def test_loading_migrated_config_does_not_rewrite_file(tmp_path):
    config_path = tmp_path / "config.yaml"
    ConfigManager(config_path)  # first start writes a complete, migrated file
    original = "# preserve hand edits" + chr(10) + config_path.read_text(encoding="utf-8")
    config_path.write_text(original, encoding="utf-8", newline="")
    before = config_path.stat()

    ConfigManager(config_path)

    after = config_path.stat()
    assert config_path.read_text(encoding="utf-8") == original
    assert after.st_mtime_ns == before.st_mtime_ns


def test_loading_config_needing_migration_writes_once(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("translation:\n  backend: localllm\n", encoding="utf-8")
    original_save = ConfigManager._save
    writes = []

    def counting_save(self, config):
        writes.append(config)
        return original_save(self, config)

    monkeypatch.setattr(ConfigManager, "_save", counting_save)
    ConfigManager(config_path)

    assert len(writes) == 1
    assert yaml.safe_load(config_path.read_text(encoding="utf-8"))["translation"]["backend"] == "llama"


def test_desktop_backend_parses_structured_subtitle_latency_event():
    payload = _parse_structured_subtitle_event(
        '__ST_SUBTITLE_EVENT__{"timestamp":"00:00:01,000 -> 00:00:02,000",'
        '"original":"hello","translated":"你好","total_latency_ms":812.4}'
    )

    assert payload["translated"] == "你好"
    assert payload["total_latency_ms"] == 812.4


def test_desktop_backend_extracts_legacy_latency_log_without_polluting_translation():
    text, metrics = _extract_latency_metrics(
        "00:00:01,000 --> 00:00:02,000 你好 "
        "[Latency: ASR 420ms | LLM 1211ms | Queue 35ms | Total 2080ms]"
    )

    assert text.endswith("你好")
    assert "[Latency:" not in text
    assert metrics == {
        "asr_latency_ms": 420.0,
        "llm_latency_ms": 1211.0,
        "translation_queue_latency_ms": 35.0,
        "total_latency_ms": 2080.0,
    }


def test_terminology_v2_defaults_and_alias_persistence(tmp_path):
    manager = ConfigManager(tmp_path / "config.yaml")
    defaults = manager.get_config()["terminology"]
    assert defaults["schema_version"] == 2
    assert defaults["active_categories"] == ["hololive_vtuber"]
    assert defaults["builtin_disabled"] == []
    assert defaults["use_terminology_glossary"] is True
    manager.update_section("terminology", {"glossary_list": [
        {"original": "Term", "translated": "Target", "aliases": " alias, alias, other "},
    ]})
    saved = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    assert saved["terminology"]["glossary_list"][0]["aliases"] == ["alias", "other"]


def test_existing_config_without_user_switch_stays_off(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("terminology: {}", encoding="utf-8")
    assert ConfigManager(path).get_config()["terminology"]["use_terminology_glossary"] is False


def _icacls(path, *arguments):
    return subprocess.run(
        ["icacls", str(path), *arguments], check=True,
        capture_output=True, text=True,
    ).stdout


def _current_user_sid():
    identity = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"], check=True,
        capture_output=True, text=True,
    ).stdout
    return next(csv.reader(io.StringIO(identity)))[1]


def _protect_config(path):
    sid = _current_user_sid()
    _icacls(path, "/inheritance:r", "/grant:r", f"*{sid}:(F)", "*S-1-5-18:(F)")


def _assert_protected_config(path):
    saved_acl = path.with_name(path.name + ".acl")
    try:
        _icacls(path, "/save", str(saved_acl))
        lines = saved_acl.read_text(encoding="utf-16-le").splitlines()
        dacl = next(line for line in lines if line.startswith("D:"))
        assert dacl.startswith("D:P")
        assert ";;;AU)" not in dacl
        assert ";;;BU)" not in dacl
        sid = _current_user_sid()
        # SDDL writes the built-in Administrator (RID 500, the CI runner user) as "LA".
        assert f";;;{sid})" in dacl or (sid.endswith("-500") and ";;;LA)" in dacl)
    finally:
        saved_acl.unlink(missing_ok=True)


@pytest.mark.skipif(sys.platform != 'win32', reason="Windows file DACLs")
def test_protected_config_stays_protected_after_save(tmp_path):
    config_path = tmp_path / "config.yaml"
    manager = ConfigManager(config_path)
    _protect_config(config_path)

    manager.update_section("general", {"log_level": "ERROR"})

    _assert_protected_config(config_path)
    assert yaml.safe_load(config_path.read_text(encoding="utf-8"))["general"]["log_level"] == "ERROR"


@pytest.mark.skipif(sys.platform != 'win32', reason="Windows file DACLs")
def test_reset_backup_preserves_protected_config_permissions(tmp_path):
    config_path = tmp_path / "config.yaml"
    manager = ConfigManager(config_path)
    manager.update_section("general", {"log_level": "ERROR"})
    _protect_config(config_path)

    previous = config_path.read_bytes()
    manager.reset_to_defaults()

    _assert_protected_config(config_path)
    backups = list(tmp_path.glob("config.yaml.bak-*"))
    assert len(backups) == 1
    _assert_protected_config(backups[0])
    assert backups[0].read_bytes() == previous
    assert yaml.safe_load(backups[0].read_text(encoding="utf-8"))["general"]["log_level"] == "ERROR"


@pytest.mark.skipif(sys.platform != 'win32', reason="Windows file DACLs")
def test_corrupt_config_rebuild_keeps_protected_permissions(tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("general: [unclosed", encoding="utf-8")
    _protect_config(config_path)

    ConfigManager(config_path)

    _assert_protected_config(config_path)
    backups = list(tmp_path.glob("config.yaml.corrupt-*"))
    assert len(backups) == 1
    _assert_protected_config(backups[0])


@pytest.mark.skipif(sys.platform != 'win32', reason="Windows file DACLs")
def test_inherited_config_keeps_inherited_permissions_after_save(tmp_path):
    # pytest's temp root can lack inheritable ACEs (CI runner), so give the folder one.
    folder = tmp_path / "inherit"
    folder.mkdir()
    _icacls(folder, "/grant", f"*{_current_user_sid()}:(OI)(CI)(F)")
    config_path = folder / "config.yaml"
    manager = ConfigManager(config_path)
    _icacls(config_path, "/inheritance:e")
    assert "(I)" in _icacls(config_path)

    manager.update_section("general", {"log_level": "ERROR"})

    assert "(I)" in _icacls(config_path)
    assert yaml.safe_load(config_path.read_text(encoding="utf-8"))["general"]["log_level"] == "ERROR"


@pytest.mark.skipif(sys.platform != 'win32', reason="Windows file DACLs")
def test_dacl_failure_does_not_block_config_save(tmp_path, monkeypatch, caplog):
    config_path = tmp_path / "config.yaml"
    manager = ConfigManager(config_path)
    _protect_config(config_path)

    def fail_load(*args, **kwargs):
        raise OSError("security API unavailable")

    monkeypatch.setattr(ctypes, "WinDLL", fail_load)
    manager.update_section("general", {"log_level": "ERROR"})

    assert yaml.safe_load(config_path.read_text(encoding="utf-8"))["general"]["log_level"] == "ERROR"
    assert "Could not preserve protected configuration permissions" in caplog.text


@pytest.mark.skipif(sys.platform != 'win32', reason="Windows file DACLs")
def test_keys_are_written_only_after_temp_file_is_protected(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    manager = ConfigManager(config_path)
    _protect_config(config_path)
    original_dump = yaml.safe_dump
    checked = []

    def protected_dump(data, stream, **kwargs):
        candidates = list(tmp_path.glob(".config.yaml.*.tmp"))
        assert len(candidates) == 1
        _assert_protected_config(candidates[0])
        checked.append(candidates[0])
        return original_dump(data, stream, **kwargs)

    monkeypatch.setattr(yaml, "safe_dump", protected_dump)
    manager.update_section("translation", {"openai_api_key": "test-secret"})
    assert len(checked) == 1


@pytest.mark.skipif(sys.platform != 'win32', reason="Windows file DACLs")
def test_legacy_migration_preserves_protected_permissions(tmp_path):
    legacy = tmp_path / "data" / "config.yaml"
    legacy.parent.mkdir()
    legacy.write_text("general:\n  log_level: ERROR\n", encoding="utf-8")
    _protect_config(legacy)
    config_path = tmp_path / "config.yaml"

    manager = ConfigManager(config_path)

    _assert_protected_config(config_path)
    assert manager.get_config()["general"]["log_level"] == "ERROR"


@pytest.mark.skipif(sys.platform != 'win32', reason="Windows file DACLs")
def test_dacl_api_error_code_is_logged_without_blocking_save(tmp_path, monkeypatch, caplog):
    config_path = tmp_path / "config.yaml"
    manager = ConfigManager(config_path)
    _protect_config(config_path)

    class FakeFunction:
        def __call__(self, *args):
            return 5

    class FakeDLL:
        def __init__(self):
            self.GetNamedSecurityInfoW = FakeFunction()
            self.GetSecurityDescriptorControl = FakeFunction()
            self.SetNamedSecurityInfoW = FakeFunction()
            self.LocalFree = FakeFunction()

    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: FakeDLL())
    manager.update_section("translation", {"openai_api_key": "private-test-key"})

    assert yaml.safe_load(config_path.read_text(encoding="utf-8"))["translation"]["openai_api_key"] == "private-test-key"
    assert "Windows error 5" in caplog.text
    assert str(config_path) not in caplog.text
    assert "private-test-key" not in caplog.text
