import asyncio
import hashlib
import json
import logging
import threading
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api import config, runtime
from backend.core import ja_punct_addon_installer as addon
from backend.core import model_download_manager as model_download
from backend.core import translator
from backend.core.asr_model_capabilities import ASR_MODEL_CAPABILITIES
from backend.core.config_manager import ConfigManager

UNPUNCTUATED = "test/unpunctuated"
ENV_KEY = "STREAM_TRANSLATOR_JA_PUNCT_DIR"


@pytest.fixture
def auto_addon_dependencies(monkeypatch):
    monkeypatch.setitem(ASR_MODEL_CAPABILITIES, UNPUNCTUATED, {"emits_punctuation": False})
    get_config = Mock(return_value={"translation": {"ja_punct_enabled": True}})
    is_installed = Mock(return_value=False)
    begin = Mock(return_value={"state": "downloading"})
    monkeypatch.setattr(config, "get_config_manager", lambda: Mock(get_config=get_config))
    monkeypatch.setattr(model_download, "is_installed", is_installed)
    monkeypatch.setattr(model_download.ja_punct_addon_installer, "begin", begin)
    return get_config, is_installed, begin


@pytest.mark.parametrize("model", [UNPUNCTUATED])
def test_model_download_triggers_ja_punct_addon(auto_addon_dependencies, model):
    _, _, begin = auto_addon_dependencies

    assert model_download.ModelDownloadManager()._maybe_trigger_ja_punct_addon(model) is True
    begin.assert_called_once_with()


@pytest.mark.parametrize("emits", [True, False])
def test_download_completion_hook_for_unpunctuated_models(monkeypatch, emits):
    manager = model_download.ModelDownloadManager()
    model = model_download.HAAS_MODEL_ID
    if not emits:
        monkeypatch.setitem(ASR_MODEL_CAPABILITIES[model], "emits_punctuation", False)
    download = AsyncMock()
    monkeypatch.setattr(manager, "_download_sherpa_archive", download)
    monkeypatch.setattr(model_download, "configure_dedicated_file_logger", lambda *_: Mock())

    async def run():
        task_id = await manager.start_download("parakeet-ctc-ja", model, "cpu")

        loop_thread = threading.get_ident()
        observed = []

        def trigger(_model):
            observed.append((manager.get_task(task_id).status, threading.get_ident()))

        hook = Mock(side_effect=trigger)
        monkeypatch.setattr(manager, "_maybe_trigger_ja_punct_addon", hook)
        await manager._workers[task_id]

        download.assert_awaited_once()
        if emits:
            hook.assert_not_called()
        else:
            hook.assert_called_once_with(model)
            status, thread = observed[0]
            assert status == "completed"
            assert thread != loop_thread
        assert manager.get_task(task_id).status == "completed"

    asyncio.run(run())


@pytest.mark.parametrize(("model", "enabled", "installed"), [
    (model_download.HAAS_MODEL_ID, True, False),
    (UNPUNCTUATED, True, True),
    (UNPUNCTUATED, False, False),
    ("CohereLabs/cohere-transcribe-2.0", True, False),
    ("CohereLabs/cohere-transcribe-2.0-nano", True, False),
    ("iic/SenseVoiceSmall", True, False),
    ("nvidia/parakeet-tdt-0.6b-v3", True, False),
])
def test_model_download_skips_ja_punct_addon(auto_addon_dependencies, model, enabled, installed):
    get_config, is_installed, begin = auto_addon_dependencies
    get_config.return_value = {"translation": {"ja_punct_enabled": enabled}}
    is_installed.return_value = installed

    assert model_download.ModelDownloadManager()._maybe_trigger_ja_punct_addon(model) is False
    begin.assert_not_called()


@pytest.mark.parametrize("config_unreadable", [False, True])
def test_model_download_defaults_to_enabling_ja_punct_addon(auto_addon_dependencies, config_unreadable):
    get_config, _, begin = auto_addon_dependencies
    get_config.return_value = {}
    if config_unreadable:
        get_config.side_effect = OSError("config unavailable")

    assert model_download.ModelDownloadManager()._maybe_trigger_ja_punct_addon(UNPUNCTUATED) is True
    begin.assert_called_once_with()


def test_model_download_swallows_ja_punct_addon_start_error(auto_addon_dependencies, caplog):
    _, _, begin = auto_addon_dependencies
    begin.side_effect = RuntimeError("installer unavailable")

    assert model_download.ModelDownloadManager()._maybe_trigger_ja_punct_addon(UNPUNCTUATED) is False
    begin.assert_called_once_with()
    assert "Could not start Japanese punctuation addon" in caplog.text


def test_asr_punctuation_capabilities():
    assert {name for name, info in ASR_MODEL_CAPABILITIES.items()
            if info["emits_punctuation"] is False} == set()
    for name in (
        model_download.HAAS_MODEL_ID,
        "iic/SenseVoiceSmall",
        "Qwen/Qwen3-ASR-0.6B",
        "Qwen/Qwen3-ASR-1.7B",
        "nvidia/parakeet-tdt-0.6b-v3",
    ):
        assert ASR_MODEL_CAPABILITIES[name]["emits_punctuation"] is True


@pytest.mark.parametrize(("profile", "model", "expected"), [
    ("cpu", model_download.HAAS_MODEL_ID, True),
    ("cpu", model_download.HAAS_MODEL_ID, False),
    ("cpu", "nvidia/parakeet-tdt-0.6b-v3", False),
    ("cuda", "nvidia/parakeet-tdt-0.6b-v3", False),
])
def test_to_main_args_sets_asr_no_punctuation(tmp_path, monkeypatch, profile, model, expected):
    monkeypatch.setattr("backend.core.config_manager.default_llama_gpu_layers", lambda: 0)
    manager = ConfigManager(config_path=tmp_path / "config.yaml")
    config = manager.get_config()
    config["runtime"]["profile"] = profile
    config["translation"]["backend"] = "none"
    if expected:
        monkeypatch.setitem(ASR_MODEL_CAPABILITIES[model], "emits_punctuation", False)
    engine = ASR_MODEL_CAPABILITIES[model]["engine"]
    config["transcription"].update(
        backend=engine,
        asr_compute_backend="cpu" if profile == "cpu" else "gpu",
        model=model,
        nemo_asr_model=model,
        use_qwen3_asr=False,
        use_sensevoice_asr=False,
        use_nemo_asr=engine == "parakeet-ctc-ja",
    )
    args = manager.to_main_args(config)
    assert args.get("asr_no_punctuation", False) is expected


@pytest.fixture
def installation(monkeypatch, tmp_path):
    paths = [name for name, _, _ in addon.PINNED_FILES]
    payloads = dict(zip(paths, (b"fake onnx", b'{"tokenizer":true}', b'{"config":true}')))
    pins = tuple(
        (name, len(data), hashlib.sha256(data).hexdigest()) for name, data in payloads.items()
    )
    monkeypatch.setattr(addon, "get_app_root", lambda: tmp_path)
    monkeypatch.setattr(addon, "PINNED_FILES", pins)
    monkeypatch.setattr(addon, "TOTAL_SIZE", sum(size for _, size, _ in pins))
    calls = []

    class FakeDownloader:
        def __init__(self, *, progress):
            self.progress = progress

        def download(self, url, destination):
            prefix = f"https://huggingface.co/{addon.REPO_ID}/resolve/{addon.REVISION}/"
            assert url.startswith(prefix)
            name = url.removeprefix(prefix)
            calls.append(name)
            assert not addon.install_directory().exists()
            data = payloads[name]
            destination.write_bytes(data)
            self.progress(len(data), len(data))

    monkeypatch.setattr(addon, "HttpDownloader", FakeDownloader)
    return addon.JaPunctAddonInstaller(), payloads, calls


@pytest.mark.parametrize(
    ("installed", "unpunctuated", "enabled", "supported_args", "remove_before_launch", "expected"),
    [
        pytest.param(True, True, True, {"ja_punct_enabled"}, False, True, id="enabled"),
        pytest.param(True, True, False, {"ja_punct_enabled"}, False, False, id="disabled"),
        pytest.param(True, False, True, {"ja_punct_enabled"}, False, False, id="punctuated"),
        pytest.param(False, True, True, {"ja_punct_enabled"}, False, False, id="not-installed"),
        pytest.param(True, True, True, {"asr_no_punctuation"}, False, False, id="unsupported"),
        pytest.param(True, True, True, None, False, False, id="probe-unavailable"),
        pytest.param(True, True, True, {"ja_punct_enabled"}, True, False, id="removed-before-launch"),
    ],
)
def test_translator_gates_ja_punct_at_launch(
    installation, monkeypatch, caplog,
    installed, unpunctuated, enabled, supported_args, remove_before_launch, expected,
):
    installer, _, _ = installation
    if installed:
        installer.install()
        assert addon.is_installed()

    monkeypatch.setattr(translator.sys, "frozen", False, raising=False)
    monkeypatch.setattr(translator, "_resolve_profile_python", lambda *_: None)
    monkeypatch.setattr(translator, "_get_supported_cli_args", lambda *_: supported_args)
    monkeypatch.setattr(translator, "persistent_process", None)
    monkeypatch.setattr(translator, "apply_model_cache_environment", lambda: {ENV_KEY: "stale"})
    monkeypatch.setattr("backend.core.reading_addon_installer.apply_reading_addon_environment", lambda _: None)
    monkeypatch.setattr("backend.core.ytdlp_addon.apply_ytdlp_addon_environment", lambda _: None)

    context = translator.TranslationContext(
        {"asr_no_punctuation": unpunctuated, "ja_punct_enabled": enabled},
        task_id="ja-punct-gating",
    )
    build_command = context._build_command_args

    def build_command_before_launch():
        cmd = build_command()
        assert ("--ja_punct_enabled" in cmd) is (expected or remove_before_launch)
        if remove_before_launch:
            assert installer.remove()["installed"] is False
        return cmd

    def capture_launch(cmd, *, env, **kwargs):
        assert ("--ja_punct_enabled" in cmd) is expected
        if expected:
            assert env[ENV_KEY] == str(addon.install_directory())
        else:
            assert ENV_KEY not in env
        raise asyncio.CancelledError

    monkeypatch.setattr(context, "_build_command_args", build_command_before_launch)
    monkeypatch.setattr(translator, "popen_external", capture_launch)
    context.running = True
    with caplog.at_level(logging.INFO, logger=translator.logger.name):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(context._process_loop())

    assert ("Active runtime does not support --ja_punct_enabled" in caplog.text) is (
        installed and unpunctuated and enabled and "ja_punct_enabled" not in (supported_args or set())
    )


def test_install_and_remove(installation):
    installer, payloads, calls = installation
    installer.install()
    assert calls == list(payloads)
    assert addon.is_installed()
    root = addon.install_directory()
    manifest = json.loads((root / ".complete.json").read_text(encoding="utf-8"))
    assert manifest["repo_id"] == addon.REPO_ID
    assert manifest["revision"] == addon.REVISION
    assert manifest["files"] == {
        name: {"size": size, "sha256": digest} for name, size, digest in addon.PINNED_FILES
    }
    assert {name: (root / name).read_bytes() for name in payloads} == payloads
    assert list(root.parent.iterdir()) == [root]
    assert installer.status()["progress"] == 1.0
    env = {ENV_KEY: "stale"}
    addon.apply_ja_punct_addon_environment(env)
    assert env[ENV_KEY] == str(root)

    assert installer.remove()["state"] == "idle"
    assert not root.exists()
    assert not list(root.parent.iterdir())
    addon.apply_ja_punct_addon_environment(env)
    assert ENV_KEY not in env


@pytest.mark.parametrize(("corrupt", "message"), [
    (lambda data: bytes([data[0] ^ 1]) + data[1:], "SHA-256"),
    (lambda data: data + b"!", "檔案大小"),
])
def test_install_rejects_corrupt_last_download(installation, corrupt, message):
    installer, payloads, calls = installation
    last_file = next(reversed(payloads))
    payloads[last_file] = corrupt(payloads[last_file])
    installer.install()
    assert calls == list(payloads)
    status = installer.status()
    assert status["state"] == "error"
    assert message in status["error"]
    assert last_file in status["error"]
    assert not addon.is_installed()
    assert not addon.install_directory().exists()
    assert not list(addon.install_directory().parent.iterdir())


@pytest.mark.parametrize("damage", ["revision", "sha256", "size", "missing"])
def test_installed_requires_matching_manifest_and_files(installation, damage):
    installer, payloads, _ = installation
    installer.install()
    root = addon.install_directory()
    name = next(iter(payloads))
    if damage == "missing":
        (root / name).unlink()
    elif damage == "size":
        (root / name).write_bytes(b"")
    else:
        path = root / ".complete.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if damage == "revision":
            manifest["revision"] = "old"
        else:
            manifest["files"][name]["sha256"] = "invalid"
        path.write_text(json.dumps(manifest), encoding="utf-8")
    assert not addon.is_installed()


def test_runtime_routes(installation, monkeypatch):
    installer, payloads, calls = installation
    monkeypatch.setattr(runtime, "ja_punct_addon_installer", installer)
    original_downloader = addon.HttpDownloader
    entered = threading.Event()
    release = threading.Event()
    worker = None

    class BlockingDownloader(original_downloader):
        def download(self, url, destination):
            nonlocal worker
            worker = threading.current_thread()
            entered.set()
            if not release.wait(timeout=5):
                raise RuntimeError("Timed out waiting for the test to release the downloader")
            super().download(url, destination)

    monkeypatch.setattr(addon, "HttpDownloader", BlockingDownloader)
    app = FastAPI()
    app.include_router(runtime.router, prefix="/api")
    path = "/api/runtime/ja-punct-addon"
    with TestClient(app) as client:
        response = client.get(path)
        assert response.status_code == 200
        assert response.json() == {"success": True, "data": installer.status()}
        assert response.json()["data"]["installed"] is False
        try:
            response = client.post(f"{path}/install")
            assert response.status_code == 200
            assert response.json()["data"]["state"] == "downloading"
            assert entered.wait(timeout=5)
            assert worker.name == "ja-punct-addon-install"
            assert worker.daemon
            assert client.post(f"{path}/install").json()["data"]["state"] == "downloading"
            assert client.delete(path).status_code == 409
        finally:
            release.set()
            if worker is not None:
                worker.join(timeout=5)

        assert calls == list(payloads)
        assert client.get(path).json()["data"]["installed"] is True
        response = client.delete(path)
        assert response.status_code == 200
        assert response.json()["data"]["installed"] is False
        assert response.json()["data"]["state"] == "idle"


def test_ja_punct_config_defaults_and_persistence(tmp_path, monkeypatch):
    monkeypatch.setattr("backend.core.config_manager.default_llama_gpu_layers", lambda: 0)
    path = tmp_path / "config.yaml"
    path.write_text("translation: {}\n", encoding="utf-8")
    manager = ConfigManager(config_path=path)
    defaults = {"ja_punct_enabled": True, "disable_ja_filler_guard": False}

    def values(config):
        return {key: config["translation"][key] for key in defaults}

    def disk_values():
        return values(yaml.safe_load(path.read_text(encoding="utf-8")))

    assert values(manager.get_config()) == defaults
    assert disk_values() == defaults
    updated = {"ja_punct_enabled": False, "disable_ja_filler_guard": True}
    manager.update_section("translation", updated)
    assert disk_values() == updated
    reloaded = ConfigManager(config_path=path)
    assert values(reloaded.get_config()) == updated
    args = {}
    config = reloaded.get_config()
    reloaded._apply_translation_parameters(config, args, config["translation"])
    assert {key: args[key] for key in defaults} == updated

    manager.update_section("translation", {"ja_punct_enabled": None, "disable_ja_filler_guard": "false"})
    assert disk_values() == defaults
