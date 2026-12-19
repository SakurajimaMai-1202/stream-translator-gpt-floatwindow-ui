import pytest
import yaml

from backend.core.config_manager import ConfigManager, HAAS_V10_MODEL_ID

LARGE = "Qwen/Qwen3-ASR-1.7B"
SMALL = "Qwen/Qwen3-ASR-0.6B"
HAAS = "third-intelligence/Haas-ja-v1.5"
V3 = "nvidia/parakeet-tdt-0.6b-v3"


@pytest.mark.parametrize("backend,field,old,compute,expected", [
    *[(engine, field, HAAS_V10_MODEL_ID, compute, expected)
      for engine in ("parakeet-ctc-ja", "nemo", "parakeet")
      for compute, expected in (("cpu", HAAS), ("gpu", LARGE))
      for field in ("model", "nemo_asr_model")],
    ("faster-whisper", "model", "tiny", "gpu", LARGE),
    ("simul_streaming", "model", "base", "cpu", LARGE),
    ("simul-streaming", "model", "small", "gpu", LARGE),
    ("faster-whisper-simul", "model", "large-v3", "cpu", LARGE),
    ("fun-asr", "fun_asr_model", "FunAudioLLM/Fun-ASR-Nano-2512", "cpu", SMALL),
    ("fun-asr-nano", "model", "FunAudioLLM/Fun-ASR-MLT-Nano-2512", "gpu", SMALL),
    ("parakeet-ctc-ja", "nemo_asr_model", "nvidia/parakeet-tdt_ctc-1.1b", "gpu", V3),
    ("qwen3-asr", "qwen3_asr_model", "neosophie/Qwen3-ASR-1.7B-JA", "gpu", LARGE),
    ("qwen3-asr", "model", "jaykwok/Qwen3-ASR-1.7B-JA-Anime-Galgame", "cpu", LARGE),
    *[("parakeet-ctc-ja", field, model, compute, expected)
      for model in ("nvidia/parakeet-tdt_ctc-0.6b-ja", "grider-transwithai/parakeet-ctc-1.1b-ja")
      for field in ("model", "nemo_asr_model")
      for compute, expected in (("cpu", HAAS), ("gpu", LARGE))],
])
def test_load_merge_import_and_file_args(tmp_path, monkeypatch, backend, field, old, compute, expected):
    monkeypatch.setattr("backend.core.config_manager.get_packaged_runtime_profile", lambda: None)
    path = tmp_path / "config.yaml"
    legacy = {"runtime": {"profile": "cuda"}, "input": {"audio_source": "file"},
              "transcription": {"backend": backend, field: old, "asr_compute_backend": compute}}
    if old == HAAS_V10_MODEL_ID:
        legacy["transcription"]["language"] = "auto"
    path.write_text(yaml.safe_dump(legacy), encoding="utf-8")
    manager = ConfigManager(path)
    for config in (manager.get_config(), manager.update_config(legacy), manager.replace_config(legacy)):
        tr = config["transcription"]
        if old == HAAS_V10_MODEL_ID and compute == "cpu":
            assert tr["language"] == "ja"
            assert tr["nemo_asr_model"] == HAAS
            assert tr["asr_compute_backend"] == "cpu"
        if old == HAAS_V10_MODEL_ID and compute == "gpu":
            assert tr["nemo_asr_model"] == V3
        assert tr["model"] == expected
        assert tr["backend"] == ("parakeet-ctc-ja" if expected in (HAAS, V3) else "qwen3-asr")
        args = manager.to_main_args(config)
        assert args["model"] == expected
        for data in (tr, args):
            assert not {"use_fun_asr", "fun_asr_model", "fun_asr_device", "use_faster_whisper",
                        "use_simul_streaming", "simul_streaming_encoder"}.intersection(data)


@pytest.mark.parametrize("explicit", [False, True])
def test_stale_haas_preference_keeps_qwen(tmp_path, explicit):
    manager = ConfigManager(tmp_path / "config.yaml")
    manager.update_config({"transcription": {"backend": "qwen3-asr", "model": LARGE,
                                             "asr_compute_backend": "cpu", "language": "en"}})
    patch = {"nemo_asr_model": HAAS_V10_MODEL_ID}
    if explicit:
        patch["backend"] = "qwen3-asr"
    tr = manager.update_config({"transcription": patch})["transcription"]
    assert tr["backend"] == "qwen3-asr"
    assert tr["model"] == LARGE
    assert tr["language"] == "en"
    assert tr["nemo_asr_model"] == HAAS


@pytest.mark.parametrize("flag,expected", [
    ("use_faster_whisper", LARGE), ("use_simul_streaming", LARGE), ("use_fun_asr", SMALL),
])
def test_flag_only_settings(tmp_path, flag, expected):
    manager = ConfigManager(tmp_path / "config.yaml")
    config = manager.replace_config({"transcription": {flag: True}})
    assert config["transcription"]["backend"] == "qwen3-asr"
    assert flag not in config["transcription"]
    assert manager.to_main_args(config)["model"] == expected


def test_unknown_model_uses_supported_fallback(tmp_path):
    manager = ConfigManager(tmp_path / "config.yaml")
    config = manager.update_config({"transcription": {"backend": "qwen3-asr", "qwen3_asr_model": "unknown"}})
    assert manager.to_main_args(config)["model"] in (SMALL, LARGE)


@pytest.mark.parametrize("saved,expected", [
    ({"backend": "qwen3-asr", "use_sensevoice_asr": True}, "sensevoice"),
    ({"backend": "sensevoice", "use_openai_transcription_api": True}, "openai-api"),
    ({"backend": "faster-whisper", "use_qwen3_asr": True, "qwen3_asr_model": SMALL}, "qwen3-asr"),
    ({"backend": "faster-whisper", "use_qwen3_asr": True, "model": SMALL}, "qwen3-asr"),
    ({"use_openai_transcription_api": True, "use_qwen3_asr": True}, "qwen3-asr"),
    ({"transcription_engine": "sensevoice", "use_fun_asr": True}, "sensevoice"),
])
def test_saved_engine_priority(tmp_path, saved, expected):
    manager = ConfigManager(tmp_path / "config.yaml")
    config = manager.replace_config({"transcription": saved})
    assert config["transcription"]["backend"] == expected
    args = manager.to_main_args(config)
    assert args[{"sensevoice": "use_sensevoice_asr", "openai-api": "use_openai_transcription_api",
                 "qwen3-asr": "use_qwen3_asr"}[expected]]
    if SMALL in saved.values():
        assert args["model"] == SMALL


@pytest.mark.parametrize("compute, expected", [("cpu", HAAS), ("gpu", LARGE)])
def test_model_only_v10_haas_is_inferred_as_haas(tmp_path, monkeypatch, compute, expected):
    monkeypatch.setattr("backend.core.config_manager.get_packaged_runtime_profile", lambda: None)
    manager = ConfigManager(tmp_path / "config.yaml")
    config = manager.replace_config({"runtime": {"profile": "cuda"}, "transcription": {
        "model": HAAS_V10_MODEL_ID, "asr_compute_backend": compute}})
    tr = config["transcription"]
    assert tr["model"] == expected
    assert tr["backend"] == ("parakeet-ctc-ja" if compute == "cpu" else "qwen3-asr")


def test_explicit_engine_override_beats_stale_flags():
    from backend.core.config_manager import migrate_asr
    config = {"runtime": {"profile": "cpu"}, "transcription": {
        "backend": "qwen3-asr", "use_qwen3_asr": True, "asr_compute_backend": "cpu"}}
    migrate_asr(config, {"transcription_engine": "sensevoice", "use_qwen3_asr": True})
    tr = config["transcription"]
    assert tr["backend"] == "sensevoice"
    assert tr.get("use_sensevoice_asr") is True and not tr.get("use_qwen3_asr")


@pytest.mark.parametrize("value,expected", [
    (0, 0), (1, 1), (7, 7), (32, 32), (-1, 0), (33, 0),
    (True, 0), (False, 0), ("6", 0), (6.0, 0), (None, 0),
])
def test_cpu_asr_threads_load_and_save(tmp_path, value, expected):
    path = tmp_path / "config.yaml"
    assert ConfigManager.DEFAULT_CONFIG["transcription"]["cpu_asr_threads"] == 0
    data = {"transcription": {"cpu_asr_threads": value}}
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    manager = ConfigManager(path)
    loaded = manager.get_config()["transcription"]["cpu_asr_threads"]
    assert type(loaded) is int and loaded == expected
    manager.update_config(data)
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))["transcription"]["cpu_asr_threads"]
    assert type(saved) is int and saved == expected
    assert manager.to_main_args()["cpu_asr_threads"] == expected


@pytest.mark.parametrize("value,expected", [
    ("off", "off"), ("adjacent", "adjacent"), ("duo", "adjacent"), ("full", "full"), ("invalid", "adjacent"),
    (True, "adjacent"), (None, "adjacent"),
])
def test_haas_p4t_config_round_trip(tmp_path, value, expected):
    path = tmp_path / "config.yaml"
    assert ConfigManager.DEFAULT_CONFIG["transcription"]["haas_p4t"] == "adjacent"
    data = {"transcription": {"haas_p4t": value}}
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    manager = ConfigManager(path)
    assert manager.to_main_args()["haas_p4t"] == expected
    manager.update_config(data)
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["transcription"]["haas_p4t"] == expected
