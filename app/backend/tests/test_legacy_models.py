import asyncio
import os
import subprocess

import pytest
from fastapi import HTTPException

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
    assert listed[HF]["path"] == str(tmp_path / HF_PATH)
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
    assert manager.list_legacy_models() == []
    assert manager.delete_legacy_models([HF])[0]["status"] == "error"
    assert link.is_dir()


def test_size_skips_nested_links(manager, tmp_path):
    model = tmp_path / HF_PATH
    model.mkdir(parents=True)
    kept = tmp_path / "kept"
    kept.mkdir()
    (kept / "weights").write_bytes(b"123")
    directory_link(model / "nested", kept)
    assert manager.list_legacy_models()[0]["size_bytes"] == 0
    assert manager.delete_legacy_models([HF])[0]["status"] == "deleted"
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
        assert path.name.startswith(".deleted-")
        if path.parent.name == "hub":
            raise PermissionError
        rmtree(path)

    monkeypatch.setattr(downloads.shutil, "rmtree", cleanup)
    failed, deleted = manager.delete_legacy_models([HF, f"sherpa:{BUNDLE}"])
    assert failed["status"] == "error" and failed["message"]
    assert deleted["status"] == "deleted"


def test_download_blocks_legacy_delete(manager, tmp_path, monkeypatch):
    from backend.api import models

    monkeypatch.setattr(models, "get_model_download_manager", lambda: manager)
    (tmp_path / HF_PATH).mkdir(parents=True)
    manager._model_workers[("cpu", "other")] = "busy"
    with pytest.raises(HTTPException) as error:
        asyncio.run(models.delete_legacy_models(models.LegacyDeleteRequest(ids=[HF])))
    assert error.value.status_code == 409
    assert (tmp_path / HF_PATH).is_dir()
