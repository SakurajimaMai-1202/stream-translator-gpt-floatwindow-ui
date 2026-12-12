import asyncio
import os
import subprocess

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend.core import model_download_manager as downloads


HF = "hf:Systran/faster-whisper-tiny"
HF_PATH = "hub/models--Systran--faster-whisper-tiny"
BUNDLE = "sherpa-onnx-funasr-nano-int8-2025-12-30"


@pytest.fixture
def manager(tmp_path, monkeypatch):
    monkeypatch.setattr(downloads, "get_model_storage_root", lambda: tmp_path)
    return downloads.ModelDownloadManager()


def test_legacy_scope_and_mixed_delete(manager, tmp_path):
    kept = [
        "hub/models--Qwen--Qwen3-ASR-1.7B",
        "hub/models--nvidia--parakeet-tdt-0.6b-v3",
        "hub/models--Systran--faster-whisper-tiny-extra",
        "modelscope/models/iic/SenseVoiceSmall",
        "modelscope/FunAudioLLM/Fun-ASR-Nano-2512",
        "sherpa-onnx/unknown",
        "sherpa-onnx/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17",
    ]
    cpu = f"sherpa-onnx/{BUNDLE}"
    for name in [HF_PATH, cpu, *kept]:
        (tmp_path / name).mkdir(parents=True)
        (tmp_path / name / "weights").write_bytes(b"123")

    listed = {item["id"]: item for item in manager.list_legacy_models()}
    assert set(listed) == {HF, f"sherpa:{BUNDLE}"}
    assert listed[HF]["size_bytes"] == 3
    assert "path" not in listed[HF]
    ids = ["hf:../unknown", "hf:Qwen/Qwen3-ASR-1.7B", "unknown", HF, f"{HF}-extra", HF]
    results = manager.delete_legacy_models(ids)
    assert [r["id"] for r in results] == ids
    assert [r["status"] for r in results] == [
        "error", "error", "error", "deleted", "error", "not_found",
    ]
    assert not (tmp_path / HF_PATH).exists()
    assert all((tmp_path / name / "weights").is_file() for name in [cpu, *kept])


def directory_link(link, target):
    if os.name == "nt":
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
        )
        if result.returncode:
            pytest.skip(f"Cannot create junction: {result.stderr!r}")
    else:
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            pytest.skip(str(exc))


@pytest.mark.parametrize("name", ["hub", HF_PATH])
def test_refuse_linked_model_or_cache(manager, tmp_path, name):
    target = tmp_path / "kept"
    target.mkdir()
    if name == "hub":
        (target / "models--Systran--faster-whisper-tiny").mkdir()
    link = tmp_path / name
    link.parent.mkdir(exist_ok=True)
    directory_link(link, target)
    row, = manager.list_legacy_models()
    assert row["id"] == HF and row["manual_only"] and row["size_bytes"] is None
    assert row["label"].endswith("（此路徑是連結，請手動刪除）")
    assert manager.delete_legacy_models([HF])[0]["status"] == "error"
    assert link.is_dir()


def snapshot_link(model, target):
    snapshot = model / "snapshots" / "x"
    snapshot.mkdir(parents=True)
    try:
        os.symlink(target, snapshot / "model.bin")
    except PermissionError as exc:
        pytest.skip(str(exc))
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip(str(exc))
        raise


def test_hf_snapshot_counts_blob_once_and_deletes(manager, tmp_path):
    model = tmp_path / HF_PATH
    (model / "blobs").mkdir(parents=True)
    (model / "blobs" / "abc").write_bytes(b"123")
    snapshot_link(model, os.path.join("..", "..", "blobs", "abc"))

    item, = manager.list_legacy_models()
    assert item["id"] == HF
    assert item["size_bytes"] == 3
    assert not item["manual_only"]
    assert manager.delete_legacy_models([HF])[0]["status"] == "deleted"
    assert not list(model.parent.iterdir())


def test_retry_with_dangling_snapshot_link(manager, tmp_path):
    model = tmp_path / HF_PATH
    (model / "blobs").mkdir(parents=True)
    (model / "blobs" / "abc").write_bytes(b"123")
    snapshot_link(model, os.path.join("..", "..", "blobs", "abc"))
    (model / "blobs" / "abc").unlink()  # an interrupted rmtree removed the blob first

    assert manager.delete_legacy_models([HF])[0]["status"] == "deleted"
    assert not model.exists()


def test_refuse_snapshot_link_outside_model(manager, tmp_path):
    model = tmp_path / HF_PATH
    outside = model.with_name(model.name + "-extra") / "weights"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"keep")
    snapshot_link(model, outside)

    assert manager.delete_legacy_models([HF])[0]["status"] == "error"
    assert (model / "snapshots" / "x" / "model.bin").is_symlink()
    assert outside.read_bytes() == b"keep"


def test_size_skips_nested_links(manager, tmp_path):
    model = tmp_path / HF_PATH
    model.mkdir(parents=True)
    kept = tmp_path / "kept"
    kept.mkdir()
    (kept / "weights").write_bytes(b"123")
    directory_link(model / "nested", kept)
    assert manager.list_legacy_models()[0]["size_bytes"] == 0
    assert manager.delete_legacy_models([HF])[0]["status"] == "error"
    assert (model / "nested").is_dir()
    assert (kept / "weights").read_bytes() == b"123"


def test_user_cache_is_excluded(manager, tmp_path, monkeypatch):
    monkeypatch.setattr(downloads.Path, "home", classmethod(lambda cls: tmp_path))
    root = tmp_path / ".cache" / "huggingface"
    monkeypatch.setattr(downloads, "get_model_storage_root", lambda: root)
    (root / HF_PATH).mkdir(parents=True)
    assert manager.list_legacy_models() == []
    assert manager.delete_legacy_models([HF])[0]["status"] == "error"
    assert (root / HF_PATH).exists()


def test_cleanup_failure_does_not_stop_batch(manager, tmp_path, monkeypatch):
    (tmp_path / HF_PATH).mkdir(parents=True)
    (tmp_path / "sherpa-onnx" / BUNDLE).mkdir(parents=True)
    rmtree = downloads.shutil.rmtree

    def cleanup(path):
        assert path.name.startswith(".deleted-legacy-")
        if path.parent.name == "hub":
            raise PermissionError
        rmtree(path)

    monkeypatch.setattr(downloads.shutil, "rmtree", cleanup)
    failed, deleted = manager.delete_legacy_models([HF, f"sherpa:{BUNDLE}"])
    assert failed["status"] == "error" and failed["message"]
    assert deleted["status"] == "deleted"
    assert str(tmp_path) not in failed["message"]
    retry, = manager.list_legacy_models()
    tombstone, = (tmp_path / "hub").iterdir()
    assert retry["id"] == f"retry:{(tmp_path / HF_PATH).name}:{tombstone.name[-32:]}"
    assert retry["kind"] == "retry"
    assert retry["label"] == "Faster Whisper tiny（上次未刪完，可重試）"
    monkeypatch.setattr(downloads.shutil, "rmtree", rmtree)
    assert manager.delete_legacy_models([retry["id"]])[0]["status"] == "deleted"
    assert not tombstone.exists()
    assert manager.list_legacy_models() == []


def test_download_blocks_legacy_delete(manager, tmp_path, monkeypatch):
    from backend.api import models

    monkeypatch.setattr(models, "get_model_download_manager", lambda: manager)
    (tmp_path / HF_PATH).mkdir(parents=True)
    manager._model_workers[("cpu", "other")] = "busy"
    with pytest.raises(HTTPException) as error:
        asyncio.run(models.delete_legacy_models(models.LegacyDeleteRequest(ids=[HF])))
    assert error.value.status_code == 409
    assert (tmp_path / HF_PATH).is_dir()


def test_retry_requires_exact_name_and_root(manager, tmp_path):
    name = (tmp_path / HF_PATH).name
    token = "a" * 32
    for root, dirname, suffix in [
        ("hub", name, token + "x"), ("hub", "unknown", token), ("sherpa-onnx", name, token),
    ]:
        (tmp_path / root / f".deleted-legacy-{dirname}-{suffix}").mkdir(parents=True)
        assert manager.delete_legacy_models([f"retry:{dirname}:{suffix}"])[0]["status"] == "error"
    assert manager.list_legacy_models() == []


@pytest.mark.parametrize("bundle", downloads.LEGACY_SHERPA)
def test_archives_only_regular_files(manager, tmp_path, bundle):
    root = tmp_path / "sherpa-onnx"
    root.mkdir()
    paths = [root / (bundle + suffix) for suffix in (".tar.bz2", ".tar.bz2.part")]
    for path in paths:
        path.write_bytes(b"123")
    ids = [f"archive:{path.name}" for path in paths]
    assert {(m["id"], m["kind"], m["size_bytes"]) for m in manager.list_legacy_models()} == {
        (key, "archive", 3) for key in ids
    }
    assert [r["status"] for r in manager.delete_legacy_models(ids)] == ["deleted", "deleted"]
    assert not any(root.iterdir())
    paths[0].mkdir()
    assert manager.list_legacy_models() == []
    assert manager.delete_legacy_models(ids[:1])[0]["status"] == "error"
    assert paths[0].is_dir()


def test_ignore_file_at_directory_target(manager, tmp_path):
    path = tmp_path / HF_PATH
    path.parent.mkdir()
    path.write_bytes(b"keep")
    assert manager.list_legacy_models() == []
    assert manager.delete_legacy_models([HF])[0]["status"] == "error"
    assert path.read_bytes() == b"keep"


def test_no_windows_stat_constant(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.delattr(downloads.stat, "FILE_ATTRIBUTE_REPARSE_POINT", raising=False)
    assert not downloads._is_link(os.lstat(tmp_path))
    assert downloads._is_link(SimpleNamespace(st_mode=0, st_file_attributes=0x400))


def test_legacy_api(manager, tmp_path, monkeypatch):
    from backend.api import models

    monkeypatch.setattr(models, "get_model_download_manager", lambda: manager)
    app = FastAPI()
    app.include_router(models.router, prefix="/api")
    (tmp_path / HF_PATH).mkdir(parents=True)
    url = "/api/models/legacy"
    with TestClient(app) as client:
        response = client.get(url)
        assert response.status_code == 200
        assert response.json() == {"models": [{
            "id": HF, "label": "Faster Whisper tiny", "kind": "hf",
            "size_bytes": 0, "manual_only": False,
        }]}
        for ids in ([HF, HF], [HF] + [str(i) for i in range(50)]):
            assert client.post(url + "/delete", json={"ids": ids}).status_code == 422
        response = client.post(url + "/delete", json={"ids": [HF]})
        assert response.json() == {"results": [{"id": HF, "status": "deleted"}]}


def test_containment_uses_supplied_storage_root(tmp_path):
    storage = tmp_path / "storage"
    storage.mkdir()
    outside = tmp_path / HF_PATH
    outside.mkdir(parents=True)
    with pytest.raises(ValueError):
        downloads._check_legacy_directory(storage, outside)
