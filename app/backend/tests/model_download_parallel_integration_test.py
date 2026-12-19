import asyncio
import io
import tarfile
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.core import model_download_manager as module


def test_cpu_archive_uses_shared_downloader_and_extracts(monkeypatch, tmp_path):
    manager = module.ModelDownloadManager()
    monkeypatch.setattr(module, 'ensure_model_storage', lambda: tmp_path)
    monkeypatch.setitem(module.SHERPA_CPU_BUNDLES, 'fixture', ('test-model', ('model.onnx',)))
    calls = []
    cancel_event = Event()

    def download(self, url, destination):
        assert self._cancel is cancel_event
        calls.append((url, destination))
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(destination, 'w:bz2') as archive:
            member = tarfile.TarInfo('test-model/model.onnx')
            member.size = 5
            archive.addfile(member, io.BytesIO(b'model'))

    monkeypatch.setattr(module.HttpDownloader, 'download', download)
    asyncio.run(manager._download_sherpa_archive('task', 'fixture', cancel_event))
    assert calls[0][1].name.endswith('.part')
    assert (tmp_path / 'sherpa-onnx/test-model/model.onnx').read_bytes() == b'model'


def test_hf_prefetch_precedes_native_snapshot(monkeypatch, tmp_path):
    import huggingface_hub
    calls = []
    info = SimpleNamespace(sha='a' * 40, siblings=[])
    monkeypatch.setattr(module, 'get_huggingface_hub_cache', lambda: tmp_path)
    monkeypatch.setattr(huggingface_hub, 'HfApi', lambda: SimpleNamespace(model_info=lambda *a, **k: info))
    event = Event()

    def prefetch(*args, cancel_event):
        assert cancel_event is event
        calls.append('prefetch')

    monkeypatch.setattr(module, 'prefetch_large_files', prefetch)

    def snapshot(**kwargs):
        calls.append('snapshot')
        assert kwargs['max_workers'] == 4
        assert kwargs['cache_dir'] == str(tmp_path)
        return str(tmp_path)

    monkeypatch.setattr(huggingface_hub, 'snapshot_download', snapshot)
    asyncio.run(module.ModelDownloadManager()._download_from_hf('task', 'test/model', event))
    assert calls == ['prefetch', 'snapshot']


def test_modelscope_subprocess_enables_range_downloads(monkeypatch, tmp_path):
    manager = module.ModelDownloadManager()
    monkeypatch.setattr(manager, '_get_modelscope_cache_dir', lambda: tmp_path)
    cancel_event = Event()
    monkeypatch.setattr(manager, '_resolve_sensevoice_download_python', lambda event: 'python')

    def popen(*args, **kwargs):
        env = kwargs['env']
        assert env['MODELSCOPE_DOWNLOAD_PARALLEL_WORKERS'] == '4'
        assert env['MODELSCOPE_DOWNLOAD_PARALLELS'] == '4'
        assert env['MODELSCOPE_DOWNLOAD_PARALLEL_THRESHOLD_MB'] == '16'
        return SimpleNamespace(returncode=0, poll=lambda: 0)

    monkeypatch.setattr(module.subprocess, 'Popen', popen)
    asyncio.run(manager._download_sensevoice_from_modelscope('task', 'iic/SenseVoiceSmall', cancel_event))


def test_pinned_downloads_match_cpu_model_names():
    assert set(module.PINNED_HF_DOWNLOADS) == set(module.CPU_MODEL_NAMES) | module.SUPPORTED_QWEN3_MODELS


# Small synthetic payloads exercise the production verification/publication path.
def _pinned_fixture(monkeypatch, tmp_path, model_id=module.HAAS_MODEL_ID):
    import hashlib
    manager = module.ModelDownloadManager()
    monkeypatch.setattr(manager, "_maybe_trigger_ja_punct_addon", Mock())
    monkeypatch.setattr(module, "ensure_model_storage", lambda: tmp_path)
    monkeypatch.setattr(module, "get_model_storage_root", lambda: tmp_path)
    monkeypatch.setattr(manager, "_get_hf_cache_dir", lambda: tmp_path / "hub")
    monkeypatch.setattr(manager, "_get_modelscope_cache_dir", lambda: tmp_path / "modelscope")
    repo, revision, files = module.PINNED_HF_DOWNLOADS[model_id]
    payloads = {name: name.encode() for name, _, _ in files}
    monkeypatch.setitem(module.PINNED_HF_DOWNLOADS, model_id, (repo, revision, tuple(
        (name, len(data), hashlib.sha256(data).hexdigest()) for name, data in payloads.items())))
    target = tmp_path / "sherpa-onnx" / module.SHERPA_CPU_BUNDLES[model_id][0]
    return manager, payloads, target


COHERE_2B = "CohereLabs/cohere-transcribe-2.0"


@pytest.fixture
def outdated_cohere(monkeypatch, tmp_path):
    manager, payloads, target = _pinned_fixture(monkeypatch, tmp_path, COHERE_2B)
    target.mkdir(parents=True)
    for name, data in payloads.items():
        (target / name).write_bytes(data)
    (target / "decoder.onnx").write_bytes(b"old")
    requests = []

    def download(self, url, destination):
        name = url.rsplit("/", 1)[-1]
        requests.append(name)
        destination.write_bytes(payloads[name])
        self._progress(len(payloads[name]), len(payloads[name]))
        self._progress(0, len(payloads[name]))  # Simulate a restarted transfer.

    monkeypatch.setattr(module.HttpDownloader, "download", download)
    return manager, payloads, target, requests


def test_pinned_listing_requires_complete_layout(outdated_cohere):
    manager, payloads, target, _ = outdated_cohere

    def listed():
        return next(m for m in manager.list_downloaded_models() if m.model_id == COHERE_2B)

    assert listed().update_available
    (target / "NOTICE").unlink()
    assert not listed().update_available
    (target / "NOTICE").write_bytes(payloads["NOTICE"])
    (target / "decoder.onnx").write_bytes(payloads["decoder.onnx"])
    assert not listed().update_available


@pytest.mark.parametrize("copy_only", [False, True])
def test_pinned_update_reuses_verified_files(monkeypatch, outdated_cohere, copy_only):
    manager, payloads, target, requests = outdated_cohere
    changed = {"decoder.onnx", "decoder.onnx.data", "NOTICE"}
    for name in changed:
        (target / name).write_bytes(b"old")
    if copy_only:
        monkeypatch.setattr(module.os, "link", Mock(side_effect=OSError("unsupported")))
    progress = []
    monkeypatch.setattr(manager, "_update_byte_progress", lambda *args: progress.append(args[1:3]))
    asyncio.run(manager._download_sherpa_archive("task", COHERE_2B, Event()))
    assert sorted(requests) == sorted(changed)
    assert all((target / name).read_bytes() == data for name, data in payloads.items())
    assert progress == sorted(progress)
    assert progress[-1] == (sum(map(len, payloads.values())),) * 2


def test_pinned_invalid_hard_link_never_overwrites_live_file(monkeypatch, outdated_cohere):
    manager, payloads, target, requests = outdated_cohere
    revision = module.PINNED_HF_DOWNLOADS[COHERE_2B][1]
    staging = target.with_name(f".{target.name}.{revision}.partial")
    staging.mkdir()
    live = target / "decoder.onnx"
    partial = staging / live.name
    partial.hardlink_to(live)
    # Keep the old install visible after the replacement has been downloaded.
    monkeypatch.setattr(Path, "rename", Mock(side_effect=PermissionError("busy")))
    with pytest.raises(RuntimeError, match="模型檔案正在使用中"):
        asyncio.run(manager._download_sherpa_archive("task", COHERE_2B, Event()))
    assert requests == [live.name]
    assert live.read_bytes() == b"old"
    assert not partial.samefile(live)
    assert partial.read_bytes() == payloads[live.name]


def test_pinned_missing_target_reuses_complete_staging(monkeypatch, tmp_path):
    manager, payloads, target = _pinned_fixture(monkeypatch, tmp_path)
    revision = module.PINNED_HF_DOWNLOADS[module.HAAS_MODEL_ID][1]
    staging = target.with_name(f".{target.name}.{revision}.partial")
    staging.mkdir(parents=True)
    for name, data in payloads.items():
        (staging / name).write_bytes(data)
    download = Mock(side_effect=AssertionError("unexpected download"))
    monkeypatch.setattr(module.HttpDownloader, "download", download)
    asyncio.run(manager._download_sherpa_archive("task", module.HAAS_MODEL_ID, Event()))
    download.assert_not_called()
    assert all((target / name).read_bytes() == data for name, data in payloads.items())


def test_pinned_cleanup_keeps_current_staging(outdated_cohere):
    manager, payloads, target, requests = outdated_cohere
    (target / "decoder.onnx").write_bytes(payloads["decoder.onnx"])
    revision = module.PINNED_HF_DOWNLOADS[COHERE_2B][1]
    current = target.with_name(f".{target.name}.{revision}.partial")
    current.mkdir()
    stale = [target.with_name(f".{target.name}.{rev}.partial") for rev in ("old", "older")]
    for folder in stale:
        folder.mkdir()
    asyncio.run(manager._download_sherpa_archive("task", COHERE_2B, Event()))
    assert current.is_dir()
    assert not any(folder.exists() for folder in stale)
    assert not requests


def test_pinned_out_of_order_worker_progress(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    manager, payloads, _ = _pinned_fixture(monkeypatch, tmp_path)
    progress = []
    monkeypatch.setattr(manager, "_update_byte_progress", lambda *args: progress.append(args[1]))

    def download(self, url, destination):
        data = payloads[destination.name]
        size = len(data)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda done: self._progress(done, size), [size - 1, 1, size, 0]))
        destination.write_bytes(data)

    monkeypatch.setattr(module.HttpDownloader, "download", download)
    asyncio.run(manager._download_sherpa_archive("task", module.HAAS_MODEL_ID, Event()))
    assert progress == sorted(progress)
    assert progress[-1] == sum(map(len, payloads.values()))


def test_pinned_update_redownloads_same_size_corruption(outdated_cohere):
    manager, payloads, target, requests = outdated_cohere
    (target / "encoder.onnx").write_bytes(b"x" * len(payloads["encoder.onnx"]))
    asyncio.run(manager._download_sherpa_archive("task", COHERE_2B, Event()))
    assert sorted(requests) == ["decoder.onnx", "encoder.onnx"]
    assert (target / "encoder.onnx").read_bytes() == payloads["encoder.onnx"]


def test_pinned_update_rejects_bad_download(outdated_cohere):
    manager, payloads, target, requests = outdated_cohere
    before = {p.name: p.read_bytes() for p in target.iterdir()}
    payloads["decoder.onnx"] = b"x" * len(payloads["decoder.onnx"])
    with pytest.raises(RuntimeError, match="SHA-256 驗證失敗"):
        asyncio.run(manager._download_sherpa_archive("task", COHERE_2B, Event()))
    assert requests == ["decoder.onnx"]
    assert {p.name: p.read_bytes() for p in target.iterdir()} == before


def test_pinned_update_in_use_retries_from_staging(monkeypatch, outdated_cohere):
    manager, payloads, target, requests = outdated_cohere
    before = {p.name: p.read_bytes() for p in target.iterdir()}
    rename = Path.rename

    def busy(path, destination):
        if path == target:
            raise PermissionError("busy")
        return rename(path, destination)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", busy)
        with pytest.raises(RuntimeError, match="模型檔案正在使用中，請先停止語音辨識後再更新"):
            asyncio.run(manager._download_sherpa_archive("task", COHERE_2B, Event()))
    assert {p.name: p.read_bytes() for p in target.iterdir()} == before
    assert requests == ["decoder.onnx"]
    requests.clear()
    asyncio.run(manager._download_sherpa_archive("task", COHERE_2B, Event()))
    assert not requests
    assert all((target / name).read_bytes() == data for name, data in payloads.items())


@pytest.mark.parametrize("model_id", module.PINNED_HF_DOWNLOADS)
def test_pinned_atomic_verified_install_and_progress(monkeypatch, tmp_path, model_id):
    manager, payloads, target = _pinned_fixture(monkeypatch, tmp_path, model_id)
    event = Event()
    progress = []
    monkeypatch.setattr(manager, "_update_byte_progress", lambda *args: progress.append(args))
    def download(self, url, destination):
        assert not target.exists()
        assert not any(m.model_id == model_id for m in manager.list_downloaded_models())
        assert self._cancel is event
        repo, revision, _ = module.PINNED_HF_DOWNLOADS[model_id]
        staging = target.with_name(f".{target.name}.{revision}.partial")
        name = destination.relative_to(staging).as_posix()
        assert url == f"https://huggingface.co/{repo}/resolve/{revision}/{name}"
        destination.write_bytes(payloads[name])
        self._progress(len(payloads[name]), len(payloads[name]))
    monkeypatch.setattr(module.HttpDownloader, "download", download)
    asyncio.run(manager._download_sherpa_archive("task", model_id, event))
    assert all((target / name).read_bytes() == data for name, data in payloads.items())
    assert progress[-1][1:3] == (sum(map(len, payloads.values())),) * 2
    assert any(m.model_id == model_id for m in manager.list_downloaded_models())
    # Installed targets retain the existing early-return semantics.
    monkeypatch.setattr(module.HttpDownloader, "download", lambda *a: (_ for _ in ()).throw(AssertionError()))
    asyncio.run(manager._download_sherpa_archive("task", model_id, event))
    manager.delete_model(module.SHERPA_CPU_ENGINES[model_id], model_id, "cpu")
    assert not target.exists()


@pytest.mark.parametrize("model_id,revision", [
    ("Qwen/Qwen3-ASR-0.6B", "9636b804257e068bacb791faeb3c09d9bb1bda7f"),
    ("Qwen/Qwen3-ASR-1.7B", "aaf3068dfe6b65fbde39d7d63f4b1218e621df46"),
])
def test_qwen3_pinned_registry(model_id, revision):
    from stream_translator_gpt.sherpa_onnx_models import SHERPA_CPU_MODELS
    repo, actual_revision, files = module.PINNED_HF_DOWNLOADS[model_id]
    spec = SHERPA_CPU_MODELS[model_id]
    assert repo == f"sakurasui/{model_id.split('/')[-1]}-sherpa-onnx-int8"
    assert actual_revision == revision
    assert module.SHERPA_CPU_BUNDLES[model_id] == (spec.bundle, spec.required_paths)
    assert tuple(name for name, _, _ in files) == (*spec.required_paths, "LICENSE", "NOTICE")
    assert all(size > 0 and len(sha) == 64 and int(sha, 16) for _, size, sha in files)
    assert module.ModelDownloadManager()._validate_model_id("qwen3-asr", model_id, "gpu") == model_id


@pytest.mark.parametrize("model_id", sorted(module.SUPPORTED_QWEN3_MODELS))
def test_qwen3_reuses_legacy_but_requires_tokenizer_files_with_external_data(monkeypatch, tmp_path, model_id):
    manager, _, target = _pinned_fixture(monkeypatch, tmp_path, model_id)
    (target / "tokenizer").mkdir(parents=True)
    for name in ("conv_frontend.onnx", "encoder.int8.onnx", "decoder.int8.onnx"):
        (target / name).touch()
    assert not any(m.model_id == model_id for m in manager.list_downloaded_models())
    with (target / "decoder.int8.onnx").open("wb") as decoder:
        decoder.truncate(module.QWEN3_LEGACY_DECODER_MIN_BYTES)
    assert any(m.model_id == model_id and not m.update_available for m in manager.list_downloaded_models())
    download = Mock(side_effect=AssertionError("Legacy installation should be reused"))
    monkeypatch.setattr(module.HttpDownloader, "download", download)
    asyncio.run(manager._download_sherpa_archive("task", model_id, Event()))
    download.assert_not_called()

    for name in ("decoder.int8.onnx.data", "tokenizer/vocab.json", "tokenizer/merges.txt"):
        (target / name).touch()
    assert not any(m.model_id == model_id for m in manager.list_downloaded_models())


def test_qwen3_repairs_missing_data_and_removes_old_archives(monkeypatch, tmp_path):
    model_id = "Qwen/Qwen3-ASR-0.6B"
    manager, payloads, target = _pinned_fixture(monkeypatch, tmp_path, model_id)
    for name, data in payloads.items():
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        (target / name).write_bytes(data)
    external = target / "decoder.int8.onnx.data"
    external.unlink()
    assert not any(m.model_id == model_id for m in manager.list_downloaded_models())

    archives = [target.with_name(target.name + suffix) for suffix in (".tar.bz2", ".tar.bz2.part")]
    for archive in archives:
        archive.touch()
    revision = module.PINNED_HF_DOWNLOADS[model_id][1]
    staging = target.with_name(f".{target.name}.{revision}.partial")

    def download(self, url, destination):
        destination.write_bytes(payloads[destination.relative_to(staging).as_posix()])

    monkeypatch.setattr(module.HttpDownloader, "download", download)
    asyncio.run(manager._download_sherpa_archive("task", model_id, Event()))
    assert external.read_bytes() == payloads[external.name]
    assert all(not archive.exists() for archive in archives)


@pytest.mark.parametrize("name", ["/absolute", "C:/absolute", "tokenizer/../escape", r"..\escape"])
def test_pinned_rejects_unsafe_paths(monkeypatch, tmp_path, name):
    model_id = "Qwen/Qwen3-ASR-0.6B"
    manager, _, _ = _pinned_fixture(monkeypatch, tmp_path, model_id)
    repo, revision, _ = module.PINNED_HF_DOWNLOADS[model_id]
    monkeypatch.setitem(module.PINNED_HF_DOWNLOADS, model_id, (repo, revision, ((name, 1, "0" * 64),)))
    download = Mock()
    monkeypatch.setattr(module.HttpDownloader, "download", download)
    with pytest.raises(ValueError, match="Invalid pinned"):
        asyncio.run(manager._download_sherpa_archive("task", model_id, Event()))
    download.assert_not_called()



def test_haas_v10_directory_is_legacy_only(monkeypatch, tmp_path):
    manager, _, target = _pinned_fixture(monkeypatch, tmp_path)
    old = target.with_name("Haas-ja-v1.0-onnx-quantized")
    old.mkdir(parents=True)
    for name in ("encoder.quantized.onnx", "decoder.onnx", "joiner.onnx", "tokens.txt"):
        (old / name).touch()
    assert all(m.model_id != module.HAAS_MODEL_ID for m in manager.list_downloaded_models())
    assert [row["id"] for row in manager.list_legacy_models()] == [f"sherpa:{old.name}"]


@pytest.mark.parametrize("installed", [False, True])
def test_legacy_haas_cleanup_includes_partial_downloads(monkeypatch, tmp_path, installed):
    manager, _, target = _pinned_fixture(monkeypatch, tmp_path)
    bundle = "Haas-ja-v1.0-onnx-quantized"
    paths = [target.with_name(f".{bundle}.{rev}.partial") for rev in ("old", "older")]
    if installed:
        paths.append(target.with_name(bundle))
    current = target.with_name(f".{target.name}.current.partial")
    current.mkdir(parents=True)
    for path in paths:
        path.mkdir()
        (path / "weights").write_bytes(b"x")
    row, = manager.list_legacy_models()
    assert row["id"] == f"sherpa:{bundle}"
    assert row["size_bytes"] == len(paths)
    assert manager.delete_legacy_models([row["id"]])[0]["status"] == "deleted"
    assert all(not path.exists() for path in paths)
    assert current.is_dir()


def test_legacy_haas_cleanup_includes_old_update_tombstones_and_ignores_stray_files(monkeypatch, tmp_path):
    manager, _, target = _pinned_fixture(monkeypatch, tmp_path)
    bundle = "Haas-ja-v1.0-onnx-quantized"
    tombstone = target.with_name(f".deleted-{bundle}-{'a' * 32}")
    tombstone.mkdir(parents=True)
    (tombstone / "weights").write_bytes(b"xy")
    stray = target.with_name(f".{bundle}.old.partial")
    stray.write_bytes(b"not a directory")
    v15_tombstone = target.with_name(f".deleted-{target.name}-{'b' * 32}")
    v15_tombstone.mkdir()
    row, = manager.list_legacy_models()
    assert row["id"] == f"sherpa:{bundle}"
    assert row["size_bytes"] == 2
    assert manager.delete_legacy_models([row["id"]])[0]["status"] == "deleted"
    assert not tombstone.exists()
    assert stray.is_file() and v15_tombstone.is_dir()


def test_haas_v15_directory_rejects_v10_files_with_or_without_encoder_data(monkeypatch, tmp_path):
    manager, _, target = _pinned_fixture(monkeypatch, tmp_path)
    target.mkdir(parents=True)
    for name in ("encoder.quantized.onnx", "decoder.onnx", "joiner.onnx", "tokens.txt"):
        (target / name).touch()
    assert not any(m.model_id == module.HAAS_MODEL_ID for m in manager.list_downloaded_models())

    (target / "encoder.data").touch()
    assert not any(m.model_id == module.HAAS_MODEL_ID for m in manager.list_downloaded_models())


@pytest.mark.parametrize("model_id", module.PINNED_HF_DOWNLOADS)
def test_pinned_verification_failures_are_not_installed(monkeypatch, tmp_path, model_id):
    import pytest
    for failure in ("size", "SHA-256"):
        manager, payloads, target = _pinned_fixture(monkeypatch, tmp_path / failure, model_id)
        first, corrupt, *_ = payloads
        revision = module.PINNED_HF_DOWNLOADS[model_id][1]
        staging = target.with_name(f".{target.name}.{revision}.partial")

        def download(self, url, destination):
            name = destination.relative_to(staging).as_posix()
            data = payloads[name]
            if name == corrupt:
                data = data + b"x" if failure == "size" else b"x" * len(data)
            destination.write_bytes(data)

        monkeypatch.setattr(module.HttpDownloader, "download", download)
        with pytest.raises(RuntimeError, match="檔案大小不符" if failure == "size" else "SHA-256"):
            asyncio.run(manager._download_sherpa_archive("task", model_id, Event()))
        assert (staging / first).read_bytes() == payloads[first]
        assert not (staging / corrupt).exists()
        assert not target.exists()
        assert all(not (target / name).exists() for name in payloads)
        assert not any(m.model_id == model_id for m in manager.list_downloaded_models())


@pytest.mark.parametrize("model_id", module.PINNED_HF_DOWNLOADS)
def test_pinned_task_fails_if_staging_lacks_a_required_file(monkeypatch, tmp_path, model_id):
    manager, payloads, target = _pinned_fixture(monkeypatch, tmp_path, model_id)
    repo, revision, files = module.PINNED_HF_DOWNLOADS[model_id]
    missing = "decoder.int8.onnx.data" if model_id in module.SUPPORTED_QWEN3_MODELS else "tokens.txt"
    monkeypatch.setitem(module.PINNED_HF_DOWNLOADS, model_id, (
        repo, revision, tuple(entry for entry in files if entry[0] != missing),
    ))
    staging = target.with_name(f".{target.name}.{revision}.partial")

    def download(self, url, destination):
        destination.write_bytes(payloads[destination.relative_to(staging).as_posix()])

    monkeypatch.setattr(module.HttpDownloader, "download", download)

    async def run():
        task_id = await manager.start_download(module.SHERPA_CPU_ENGINES[model_id], model_id, "cpu")
        await manager._workers[task_id]
        return manager.get_task(task_id)

    task = asyncio.run(run())
    assert task.status == "failed"
    assert "缺少必要檔案" in task.error
    assert not target.exists()


def test_haas_cancel_keeps_resumable_prefix_and_blocks_delete(monkeypatch, tmp_path):
    import pytest
    manager, payloads, target = _pinned_fixture(monkeypatch, tmp_path)
    event = Event()
    def download(self, url, destination):
        destination.write_bytes(payloads[destination.name][:2])
        event.set()
        raise InterruptedError("cancelled")
    monkeypatch.setattr(module.HttpDownloader, "download", download)
    with pytest.raises(InterruptedError):
        asyncio.run(manager._download_sherpa_archive("task", module.HAAS_MODEL_ID, event))
    assert not target.exists()
    assert not any(m.model_id == module.HAAS_MODEL_ID for m in manager.list_downloaded_models())
    manager._model_workers[("cpu", module.HAAS_MODEL_ID)] = "task"
    with pytest.raises(ValueError, match="active"):
        manager.delete_model("parakeet-ctc-ja", module.HAAS_MODEL_ID, "cpu")
    manager._model_workers.clear()
    event.clear()
    def resume(self, url, destination):
        if destination.exists():
            assert destination.read_bytes() == payloads[destination.name][:2]
        destination.write_bytes(payloads[destination.name])
    monkeypatch.setattr(module.HttpDownloader, "download", resume)
    asyncio.run(manager._download_sherpa_archive("task", module.HAAS_MODEL_ID, event))
    assert target.is_dir()


@pytest.mark.parametrize("model_id,revision,total,notice", [
    ("CohereLabs/cohere-transcribe-2.0", "547f4f99834883cb3ce964a83d538ea476f5ccfb", 2148181640, "NOTICE"),
    ("CohereLabs/cohere-transcribe-2.0-nano", "42f857274b181ea80df7f8f0ba02051f7e99c68b", 511985158, "NOTICE.md"),
])
def test_cohere_pinned_registry(model_id, revision, total, notice):
    from stream_translator_gpt.sherpa_onnx_models import SHERPA_CPU_MODELS
    repo, actual_revision, files = module.PINNED_HF_DOWNLOADS[model_id]
    spec = SHERPA_CPU_MODELS[model_id]
    assert len(actual_revision) == 40 and int(actual_revision, 16)
    if revision is not None:
        assert actual_revision == revision
    assert all(len(sha) == 64 and int(sha, 16) for _, _, sha in files)
    assert repo.split("/")[1] == spec.bundle
    assert module.SHERPA_CPU_BUNDLES[model_id] == (spec.bundle, spec.required_paths)
    assert tuple(name for name, _, _ in files) == (*spec.required_paths, "LICENSE", notice)
    assert sum(size for _, size, _ in files) == total
    with pytest.raises(ValueError, match="僅支援 CPU"):
        module.ModelDownloadManager()._validate_model_id("parakeet-ctc-ja", model_id, "gpu")


def test_haas_cpu_only_and_pinned_registry_consistency():
    import pytest
    from stream_translator_gpt.sherpa_onnx_models import SHERPA_CPU_MODELS
    manager = module.ModelDownloadManager()
    assert manager._validate_model_id("parakeet-ctc-ja", module.HAAS_MODEL_ID, "cpu") == module.HAAS_MODEL_ID
    with pytest.raises(ValueError, match="僅支援 CPU"):
        manager._validate_model_id("parakeet-ctc-ja", module.HAAS_MODEL_ID, "gpu")
    bundle, required = module.SHERPA_CPU_BUNDLES[module.HAAS_MODEL_ID]
    spec = SHERPA_CPU_MODELS[module.HAAS_MODEL_ID]
    assert (spec.bundle, spec.required_paths) == (bundle, required)
    assert bundle == "Haas-ja-v1.5-sherpa-onnx-int8"
    assert module.LEGACY_SHERPA["Haas-ja-v1.0-onnx-quantized"] == "Haas v1.0（日文，CPU 舊版）"
    assert module.PINNED_HF_DOWNLOADS[module.HAAS_MODEL_ID][0] == "sakurasui/Haas-ja-v1.5-sherpa-onnx-int8"
    assert module.PINNED_HF_DOWNLOADS[module.HAAS_MODEL_ID][1] == "a37a9abef13de1d96eaf3723f791f4c03701cb9c"
    assert required == ("encoder.int8.onnx", "decoder.onnx", "joiner.onnx", "tokens.txt")
    assert tuple(name for name, _, _ in module.PINNED_HF_DOWNLOADS[module.HAAS_MODEL_ID][2]) == (*required, "LICENSE", "NOTICE")


def test_haas_task_cancel_mid_download_never_publishes(monkeypatch, tmp_path):
    import pytest
    manager, payloads, target = _pinned_fixture(monkeypatch, tmp_path)
    entered = Event()
    def download(self, url, destination):
        destination.write_bytes(payloads[destination.name][:2])
        entered.set()
        assert self._cancel.wait(3), "test never cancelled download"
        raise InterruptedError("cancelled")
    monkeypatch.setattr(module.HttpDownloader, "download", download)
    async def scenario():
        task_id = await manager.start_download("parakeet-ctc-ja", module.HAAS_MODEL_ID, "cpu")
        worker = manager._workers[task_id]
        assert await asyncio.to_thread(entered.wait, 3)
        staging = target.with_name(f".{target.name}.{module.PINNED_HF_DOWNLOADS[module.HAAS_MODEL_ID][1]}.partial")
        assert staging.exists()
        with pytest.raises(ValueError, match="active"):
            manager.delete_model("parakeet-ctc-ja", module.HAAS_MODEL_ID, "cpu")
        assert (staging / "encoder.int8.onnx").read_bytes() == payloads["encoder.int8.onnx"][:2]
        manager.cancel(task_id)
        await asyncio.wait_for(worker, 3)
        assert manager.get_task(task_id).status == "cancelled"
    asyncio.run(scenario())
    assert not target.exists()
    assert not any(m.model_id == module.HAAS_MODEL_ID for m in manager.list_downloaded_models())



def test_haas_incomplete_target_recovers(monkeypatch, tmp_path):
    manager, payloads, target = _pinned_fixture(monkeypatch, tmp_path)
    target.mkdir(parents=True)
    (target / "encoder.quantized.onnx").write_bytes(b"old encoder")
    (target / "obsolete").write_bytes(b"old content")

    def download(self, url, destination):
        destination.write_bytes(payloads[destination.name])

    monkeypatch.setattr(module.HttpDownloader, "download", download)
    asyncio.run(manager._download_sherpa_archive("task", module.HAAS_MODEL_ID, Event()))
    assert {p.name for p in target.iterdir()} == set(payloads)
    assert all((target / name).read_bytes() == data for name, data in payloads.items())
    assert not list(target.parent.glob(".deleted-*"))
    assert not target.with_name(f".{target.name}.{module.PINNED_HF_DOWNLOADS[module.HAAS_MODEL_ID][1]}.partial").exists()


def test_haas_failed_publication_restores_incomplete_target(monkeypatch, tmp_path):
    import pytest
    manager, payloads, target = _pinned_fixture(monkeypatch, tmp_path)
    target.mkdir(parents=True)
    (target / "encoder.quantized.onnx").write_bytes(b"old encoder")
    staging = target.with_name(f".{target.name}.{module.PINNED_HF_DOWNLOADS[module.HAAS_MODEL_ID][1]}.partial")
    original_rename = Path.rename

    def rename(path, destination):
        if path == staging:
            raise OSError("publication failed")
        return original_rename(path, destination)

    def download(self, url, destination):
        destination.write_bytes(payloads[destination.name])

    monkeypatch.setattr(module.HttpDownloader, "download", download)
    monkeypatch.setattr(Path, "rename", rename)
    with pytest.raises(OSError, match="publication failed"):
        asyncio.run(manager._download_sherpa_archive("task", module.HAAS_MODEL_ID, Event()))
    assert (target / "encoder.quantized.onnx").read_bytes() == b"old encoder"
    assert all((staging / name).read_bytes() == data for name, data in payloads.items())
    assert not list(target.parent.glob(".deleted-*"))


def test_haas_delete_removes_staging_with_or_without_final(monkeypatch, tmp_path):
    for with_final in (False, True):
        manager, payloads, target = _pinned_fixture(monkeypatch, tmp_path / str(with_final))
        staging = target.with_name(f".{target.name}.{module.PINNED_HF_DOWNLOADS[module.HAAS_MODEL_ID][1]}.partial")
        staging.mkdir(parents=True)
        (staging / "encoder.int8.onnx").write_bytes(b"partial")
        stale = target.with_name(f".{target.name}.old.partial")
        stale.mkdir()
        if with_final:
            target.mkdir()
            for name, data in payloads.items():
                (target / name).write_bytes(data)
        manager.delete_model("parakeet-ctc-ja", module.HAAS_MODEL_ID, "cpu")
        assert not stale.exists()
        assert not staging.exists()
        assert not target.exists()
        assert not list(target.parent.glob(".deleted-*"))


def test_haas_cleanup_failure_completes_and_retries_outside_lock(monkeypatch, tmp_path, caplog):
    manager, payloads, target = _pinned_fixture(monkeypatch, tmp_path)
    target.mkdir(parents=True)
    (target / "obsolete").write_text("old", encoding="utf-8")
    unrelated = target.with_name(".deleted-other-bundle-stale")
    unrelated.mkdir()
    monkeypatch.setattr(module.HttpDownloader, "download",
                        lambda self, url, destination: destination.write_bytes(payloads[destination.name]))
    original = module.shutil.rmtree
    def fail_cleanup(path, *args, **kwargs):
        assert not manager._lock.locked()
        raise PermissionError("busy tombstone")
    monkeypatch.setattr(module.shutil, "rmtree", fail_cleanup)
    async def run():
        task = await manager.start_download("parakeet-ctc-ja", module.HAAS_MODEL_ID, "cpu")
        await manager._workers[task]
        assert manager._tasks[task].status == "completed"
    asyncio.run(run())
    manager._maybe_trigger_ja_punct_addon.assert_not_called()
    assert all((target / name).read_bytes() == data for name, data in payloads.items())
    assert "busy tombstone" in caplog.text
    assert list(target.parent.glob(f".deleted-{target.name}-*"))
    def cleanup(path, *args, **kwargs):
        assert not manager._lock.locked()
        return original(path, *args, **kwargs)
    monkeypatch.setattr(module.shutil, "rmtree", cleanup)
    asyncio.run(manager._download_sherpa_archive("retry", module.HAAS_MODEL_ID, Event()))
    assert not list(target.parent.glob(f".deleted-{target.name}-*"))
    assert unrelated.is_dir()


@pytest.mark.parametrize("model_id", ["CohereLabs/cohere-transcribe-2.0", "CohereLabs/cohere-transcribe-2.0-nano"])
@pytest.mark.parametrize("profile,remedy", [("cpu", "完整安裝包"), ("cuda", "重新安裝 CPU ASR Runtime")])
def test_old_cohere_runtime_prevents_start_and_download(monkeypatch, tmp_path, model_id, profile, remedy):
    from backend.core import cpu_asr_runtime as runtime
    python = str(tmp_path / "python.exe")
    monkeypatch.setattr(runtime.sys, "frozen", True, raising=False)
    monkeypatch.setattr(runtime, "resolve_profile_python", lambda *_: python)
    monkeypatch.setattr(module, "resolve_profile_python", lambda *_: python)
    monkeypatch.setattr(module, "get_packaged_runtime_profile", lambda: profile)
    args = dict(use_nemo_asr=True, nemo_asr_model=model_id, runtime_profile=profile, asr_compute_backend="cpu")
    message = runtime.cpu_asr_start_update_message(args)
    assert "Cohere" in message and remedy in message
    manager = module.ModelDownloadManager()
    with pytest.raises(ValueError) as exc:
        asyncio.run(manager.start_download("parakeet-ctc-ja", model_id, "cpu"))
    assert str(exc.value) == message
    registry = tmp_path / "Lib/site-packages/stream_translator_gpt/sherpa_onnx_models.py"
    registry.parent.mkdir(parents=True)
    registry.write_text(f'"{model_id}"', encoding="utf-8")
    assert runtime.cpu_asr_start_update_message(args) is None

    download = Mock()

    async def worker(task_id, engine, requested_model, backend, cancel_event):
        download(engine, requested_model, backend)

    monkeypatch.setattr(manager, "_run_download_task", worker)

    async def start():
        task_id = await manager.start_download("parakeet-ctc-ja", model_id, "cpu")
        await manager._workers[task_id]
        return manager.get_task(task_id)

    assert asyncio.run(start()).model_id == model_id
    download.assert_called_once_with("parakeet-ctc-ja", model_id, "cpu")
