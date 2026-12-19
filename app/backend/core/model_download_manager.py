from backend.core.app_sync import StatusPublisher
import asyncio
import copy
import hashlib
import logging
import os
import re
import shutil
import signal
import stat
import tempfile
import subprocess
import sys
import tarfile
import time
import uuid
from datetime import datetime
from pathlib import Path, PureWindowsPath
from threading import Lock
from threading import Event
from typing import Dict, List, Literal, Optional

from backend.core.asr_model_capabilities import ASR_MODEL_CAPABILITIES
from backend.core.cpu_asr_runtime import (
    CPU_MODEL_NAMES, HAAS_MODEL_ID, runtime_contains_model, cpu_model_runtime_update_message, resolve_profile_python,
)
from backend.core.http_downloader import HttpDownloader
from backend.core.logging_setup import configure_dedicated_file_logger
from backend.core.hf_parallel_download import prefetch_large_files
from backend.core.ja_punct_addon_installer import is_installed, ja_punct_addon_installer
from backend.models.model_download import ModelDownloadTask, DownloadedModelInfo, ModelComputeBackend
from backend.core.portable_paths import (
    ensure_model_storage,
    get_app_root,
    get_packaged_runtime_profile,
    get_huggingface_hub_cache,
    get_modelscope_cache,
    get_model_storage_root,
)

logger = logging.getLogger(__name__)

WORKER_STOP_TIMEOUT_SECONDS = 15

LEGACY_HF = {
    **{f"Systran/faster-whisper-{name}": f"Faster Whisper {name}"
       for name in ("tiny", "base", "small", "medium", "large-v2", "large-v3")},
    "mobiuslabsgmbh/faster-whisper-large-v3-turbo": "Faster Whisper large-v3-turbo",
    "FunAudioLLM/Fun-ASR-Nano-2512": "Fun-ASR Nano 2512",
    "FunAudioLLM/Fun-ASR-MLT-Nano-2512": "Fun-ASR MLT Nano 2512（多語言）",
    "nvidia/parakeet-tdt_ctc-0.6b-ja": "Parakeet 0.6B（日文）",
    "nvidia/parakeet-tdt_ctc-1.1b": "Parakeet 1.1B（英文）",
    "grider-transwithai/parakeet-ctc-1.1b-ja": "Parakeet 1.1B（日文）",
    "jaykwok/Qwen3-ASR-1.7B-JA-Anime-Galgame": "Qwen3-ASR 1.7B（日文動畫與 Galgame）",
    "neosophie/Qwen3-ASR-1.7B-JA": "Qwen3-ASR 1.7B（日文舊版，neosophie）",
    "thieunv/sherpa-onnx-qwen3-asr-1.7B-int8": "Qwen3-ASR 1.7B（CPU 舊版下載快取）",
}
LEGACY_HAAS = "Haas-ja-v1.0-onnx-quantized"
LEGACY_SHERPA = {
    LEGACY_HAAS: "Haas v1.0（日文，CPU 舊版）",
    "sherpa-onnx-nemo-parakeet-tdt_ctc-0.6b-ja-35000-int8": "Parakeet 0.6B（日文，CPU）",
    "sherpa-onnx-funasr-nano-int8-2025-12-30": "Fun-ASR Nano（CPU）",
}


class LegacyDownloadActiveError(RuntimeError):
    pass


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _checked_storage_root(storage: Path) -> Path:
    root = storage.resolve(strict=True)
    if root.is_relative_to((Path.home() / ".cache").resolve()):
        raise ValueError("不可清理使用者快取")
    return root


def _haas_partial(name: str) -> bool:
    """Old v1.0 pinned staging dirs and update tombstones, which no download cleans up any more."""
    return bool(re.fullmatch(rf"\.{re.escape(LEGACY_HAAS)}\.[\w.-]+\.partial", name)
                or re.fullmatch(rf"\.deleted-{re.escape(LEGACY_HAAS)}-[\w-]+", name))


def _legacy_targets(storage: Path):
    hub = storage / "hub"
    sherpa = storage / "sherpa-onnx"
    targets = {
        f"hf:{repo}": ("hf", label, hub / ("models--" + repo.replace("/", "--")))
        for repo, label in LEGACY_HF.items()
    }
    for bundle, label in LEGACY_SHERPA.items():
        targets[f"sherpa:{bundle}"] = ("sherpa", label, sherpa / bundle)
        for suffix in (".tar.bz2", ".tar.bz2.part"):
            name = bundle + suffix
            targets[f"archive:{name}"] = ("archive", f"{label}（{suffix}）", sherpa / name)

    try:
        _checked_storage_root(storage)
    except (OSError, ValueError, RuntimeError):
        return targets

    # Only discover retries beside their original allow-listed directory.
    for root in (hub, sherpa):
        allowed = {path.name: label for kind, label, path in targets.values()
                   if path.parent == root and kind in ("hf", "sherpa")}
        try:
            if _is_link(os.lstat(storage)) or _is_link(os.lstat(root)):
                continue
            names = os.listdir(root)
        except OSError:
            continue
        for name in names:
            match = re.fullmatch(r"[.]deleted-legacy-(.+)-([0-9a-f]{32})", name)
            if match and root == sherpa and _haas_partial(match[1]):
                allowed[match[1]] = LEGACY_SHERPA[LEGACY_HAAS]
            if match and match[1] in allowed:
                label = allowed[match[1]] + "（上次未刪完，可重試）"
                targets[f"retry:{match[1]}:{match[2]}"] = ("retry", label, root / name)
    return targets


def _legacy_paths(storage: Path, path: Path):
    if path.name != LEGACY_HAAS:
        yield path
        return
    _checked_storage_root(storage)
    if _is_link(os.lstat(storage)) or _is_link(os.lstat(path.parent)):
        raise _LegacyLinkError
    for name in os.listdir(path.parent):
        if name == LEGACY_HAAS:
            yield path.parent / name
        elif _haas_partial(name):
            try:
                info = os.lstat(path.parent / name)
            except OSError:
                continue
            # A stray file or link with a leftover-like name must not hide the whole entry.
            if stat.S_ISDIR(info.st_mode) and not _is_link(info):
                yield path.parent / name


class _LegacyLinkError(ValueError):
    pass


def _check_legacy_directory(storage: Path, path: Path, *, archive=False) -> os.stat_result:
    root = _checked_storage_root(storage)
    for part in (storage, path.parent, path):
        info = os.lstat(part)
        if _is_link(info):
            raise _LegacyLinkError
        expected = stat.S_ISREG if archive and part == path else stat.S_ISDIR
        if not expected(info.st_mode):
            raise ValueError("項目類型不符")
    path.resolve(strict=True).relative_to(root)
    return info


QWEN3_LEGACY_DECODER_MIN_BYTES = 64 * 1024 * 1024
QWEN3_CORE_FILES = ("conv_frontend.onnx", "encoder.int8.onnx", "decoder.int8.onnx")
QWEN3_REQUIRED_PATHS = (
    *QWEN3_CORE_FILES, "decoder.int8.onnx.data",
    "tokenizer/vocab.json", "tokenizer/merges.txt", "tokenizer/tokenizer_config.json",
)

SHERPA_CPU_BUNDLES = {
    "CohereLabs/cohere-transcribe-2.0": ("cohere-transcribe-2.0-sherpa-onnx-int8", ("encoder.onnx", "encoder.onnx.data", "decoder.onnx", "decoder.onnx.data", "tokens.txt")),
    "CohereLabs/cohere-transcribe-2.0-nano": ("cohere-transcribe-2.0-nano-sherpa-onnx-int8", ("encoder.onnx", "encoder.onnx.data", "decoder.onnx", "decoder.onnx.data", "tokens.txt")),
    HAAS_MODEL_ID: ("Haas-ja-v1.5-sherpa-onnx-int8", ("encoder.int8.onnx", "decoder.onnx", "joiner.onnx", "tokens.txt")),
    "nvidia/parakeet-tdt-0.6b-v3": ("sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8", ("encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt")),
    "iic/SenseVoiceSmall": ("sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17", ("model.int8.onnx", "tokens.txt")),
    "Qwen/Qwen3-ASR-0.6B": ("sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25", QWEN3_REQUIRED_PATHS),
    "Qwen/Qwen3-ASR-1.7B": ("sherpa-onnx-qwen3-asr-1.7B-int8", QWEN3_REQUIRED_PATHS),
}
SHERPA_RELEASE_ROOT = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models"
SHERPA_CPU_ENGINES = {
    "CohereLabs/cohere-transcribe-2.0": "parakeet-ctc-ja",
    "CohereLabs/cohere-transcribe-2.0-nano": "parakeet-ctc-ja",
    HAAS_MODEL_ID: "parakeet-ctc-ja",
    "Qwen/Qwen3-ASR-0.6B": "qwen3-asr",
    "Qwen/Qwen3-ASR-1.7B": "qwen3-asr",
    "iic/SenseVoiceSmall": "sensevoice",
    "nvidia/parakeet-tdt-0.6b-v3": "parakeet-ctc-ja",
}

QWEN3_SHARED_FILES = (
    ("tokenizer/vocab.json", 2776833, "ca10d7e9fb3ed18575dd1e277a2579c16d108e32f27439684afa0e10b1440910"),
    ("tokenizer/merges.txt", 1671853, "8831e4f1a044471340f7c0a83d7bd71306a5b867e95fd870f74d0c5308a904d5"),
    ("tokenizer/tokenizer_config.json", 12487, "4942d005604266809309cabc9f4e9cb89ce855d59b14681fdc0e1cc62ea26c4c"),
    ("LICENSE", 11358, "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"),
)

PINNED_HF_DOWNLOADS = {
    "Qwen/Qwen3-ASR-0.6B": (
        "sakurasui/Qwen3-ASR-0.6B-sherpa-onnx-int8", "9636b804257e068bacb791faeb3c09d9bb1bda7f",
        (
            ("conv_frontend.onnx", 44148281, "d22dc4423e0940e49884e903d2ea2f7e5567c14fc1aed97e4e26d6b8f208ef9e"),
            ("encoder.int8.onnx", 182491662, "60748d3e6744a57c9c91e1b17424a6c2990567e8adceb0783940c03ed98fa9d9"),
            ("decoder.int8.onnx", 3349332, "399c28906db371206ae53f15c4ccc904b9985c2d44cd7c735a7dbec3174474ca"),
            ("decoder.int8.onnx.data", 678871040, "a294a53d4294149a032be54fa544b471d857f74c7b57712f997384613650b4d4"),
            *QWEN3_SHARED_FILES,
            ("NOTICE", 1078, "d07888b2b83d61f563795f7c8a627215e2d1218f67a166149c632b8aac3922b7"),
        ),
    ),
    "Qwen/Qwen3-ASR-1.7B": (
        "sakurasui/Qwen3-ASR-1.7B-sherpa-onnx-int8", "aaf3068dfe6b65fbde39d7d63f4b1218e621df46",
        (
            ("conv_frontend.onnx", 48080441, "3cb27a9fe94d95c938e476f2012b21aba2ec0bfceef33b0e58acd208946bafdd"),
            ("encoder.int8.onnx", 314222162, "a5deedae034ece715de8ed204378d8c77f889af3a60c2566581135e84cced7cd"),
            ("decoder.int8.onnx", 4612220, "0a743168fd3be9f3c14b9275d78237f6f18598d7f32bf632309b7458decac022"),
            ("decoder.int8.onnx.data", 1886224384, "c7a28ce30bb952da015b2766215b97b264bf413c227a2d30879f92d438b0ab23"),
            *QWEN3_SHARED_FILES,
            ("NOTICE", 1002, "f25462ccb579b9131ab5f4610a09aade75ff72f4dc1c422647115a7792c855ae"),
        ),
    ),
    HAAS_MODEL_ID: (
        "sakurasui/Haas-ja-v1.5-sherpa-onnx-int8", "a37a9abef13de1d96eaf3723f791f4c03701cb9c",
        (
            ("encoder.int8.onnx", 879748302, "11a61a5faa17362deddd874aeb1c14a5500ef6674d2d195c27f3d8100e420269"),
            ("decoder.onnx", 15793936, "b0a2ea6c122a44ba4ebaf8eda5f166c7de3598dc81668df8f232c198fa85d717"),
            ("joiner.onnx", 12158641, "2ca1343a85c5d4873fc20ce92f3a6bdfcf881ff2474916a2109f3267b532183b"),
            ("tokens.txt", 28704, "ec78b13c5d9f156cf0d5fdbd6b5aec5785680f319c92630c11d5d11b14b83a84"),
            ("LICENSE", 11358, "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"),
            ("NOTICE", 1218, "b8032692b1e2819e0a1f2b177d16accfd1e3c695a6da70ac86d988a7c736b747"),
        ),
    ),
    "CohereLabs/cohere-transcribe-2.0": (
        "sakurasui/cohere-transcribe-2.0-sherpa-onnx-int8", "547f4f99834883cb3ce964a83d538ea476f5ccfb",
        (
            ("encoder.onnx", 9810832, "667d38fb12725f9bc5f1e3899659752b127ce74843d575306b2ec861554917c7"),
            ("encoder.onnx.data", 1997842432, "62fbea08306f13c47fb50c0537d3fecf21e1cd69391b54a07b582a7a182adfb5"),
            ("decoder.onnx", 646914, "f7eebbf5803b4bf586777206ab0ffa5825c2f459f7ca012e9b0ed05e305ca7ea"),
            ("decoder.onnx.data", 139661312, "b58ed114afcb2df6dd40374e6c4ef2bfb89572db10d5ae858a782e947466a5b8"),
            ("tokens.txt", 207432, "21ab6cd6f8e45f78021764f2e904e66434ff3a82508463a7f0a218eada320899"),
            ("LICENSE", 11358, "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"),
            ("NOTICE", 1360, "9131d9a05edcde4f327218ada2b8a1e3bd815b1d0eee8e3692a0bf0340698aeb"),
        ),
    ),
    "CohereLabs/cohere-transcribe-2.0-nano": (
        "sakurasui/cohere-transcribe-2.0-nano-sherpa-onnx-int8", "42f857274b181ea80df7f8f0ba02051f7e99c68b",
        (
            ("encoder.onnx", 2434985, "c4ef6ee9a3f15c99b3ee709de848e1336fc1cc4d64480ab2edae7abecf9bf76c"),
            ("encoder.onnx.data", 371791872, "3598ea22525ec29c7a4f59b13833fd98c68efb9df9cb84702de1c848307ddece"),
            ("decoder.onnx", 383733, "ff96a2ed6d20e01e09c5689e8521fab192511cf2c7fdff5bab7d51a001c9e9a4"),
            ("decoder.onnx.data", 137154560, "31124db9a39256d88a4ca846cc627ad881b1b3a6a17cc663e660a4abbd5f552e"),
            ("tokens.txt", 207432, "21ab6cd6f8e45f78021764f2e904e66434ff3a82508463a7f0a218eada320899"),
            ("LICENSE", 11358, "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"),
            ("NOTICE.md", 1218, "7d8dfc9ec5e9b0a8bd064fb7a6a091c947ee23254aca5bb3bc9a6417d927ec28"),
        ),
    ),
}

SUPPORTED_QWEN3_MODELS = {
    "Qwen/Qwen3-ASR-0.6B",
    "Qwen/Qwen3-ASR-1.7B",
}

SUPPORTED_SENSEVOICE_MODELS = {
    "iic/SenseVoiceSmall",
}

SUPPORTED_PARAKEET_MODELS = {
    "nvidia/parakeet-tdt-0.6b-v3",
}


class ModelDownloadManager:
    """模型下載任務管理器"""

    def __init__(self):
        self._tasks: Dict[str, ModelDownloadTask] = {}
        self._workers: Dict[str, asyncio.Task] = {}
        self._cancel_events: Dict[str, Event] = {}
        self._model_workers: Dict[tuple, str] = {}
        self._events = StatusPublisher("model_download.status")
        self._lock = Lock()

    def _now(self) -> datetime:
        return datetime.now()

    @staticmethod
    def _format_bytes(value: int) -> str:
        size = float(max(0, value))
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if size < 1024 or unit == "TB":
                return f"{size:.0f} {unit}" if unit in {"B", "KB"} else f"{size:.1f} {unit}"
            size /= 1024
        return f"{size:.1f} TB"

    @staticmethod
    def _has_required_paths(path: Path, required_paths: tuple[str, ...], *,
                            model_id: str | None = None, allow_legacy: bool = True) -> bool:
        """Return False for incomplete or temporarily inaccessible model folders."""
        try:
            if model_id in PINNED_HF_DOWNLOADS:
                decoder = path / "decoder.int8.onnx"
                if (allow_legacy and model_id in SUPPORTED_QWEN3_MODELS
                        and not (path / "decoder.int8.onnx.data").exists()
                        and decoder.is_file()
                        and decoder.stat().st_size >= QWEN3_LEGACY_DECODER_MIN_BYTES):
                    return (path / "tokenizer").is_dir() and all(
                        (path / name).is_file() for name in QWEN3_CORE_FILES
                    )
                return all((path / name).is_file() for name in required_paths)
            return path.is_dir() and all((path / name).exists() for name in required_paths)
        except OSError:
            logger.warning("Skipping inaccessible model directory: %s", path, exc_info=True)
            return False

    @staticmethod
    def _pinned_update_available(path: Path, model_id: str) -> bool:
        # Size-only detection misses pins with all sizes unchanged. Change at
        # least one file size or ship such updates through another mechanism.
        pin = PINNED_HF_DOWNLOADS.get(model_id)
        if not pin:
            return False
        try:
            # Check the entire layout before flagging any size difference.
            files = pin[2]
            return all((path / name).is_file() for name, _, _ in files) and any(
                (path / name).stat().st_size != size for name, size, _ in files
            )
        except OSError:
            return False

    def _get_modelscope_download_marker(self, repo_id: str) -> Path:
        namespace, name = repo_id.split("/", 1)
        # Outside SDK-owned folders; one marker covers both cache layouts without
        # creating an empty model folder that could be mistaken for an install.
        return self._get_modelscope_cache_dir() / ".downloads" / namespace / f"{name}.in-progress"

    def _update_byte_progress(self, task_id: str, downloaded: int, total: int, label: str) -> None:
        if total <= 0:
            return
        ratio = min(1.0, max(0.0, downloaded / total))
        self._update_task(
            task_id,
            progress=0.15 + ratio * 0.80,
            downloaded_bytes=min(downloaded, total),
            total_bytes=total,
            message=(
                f"{label} {ratio * 100:.1f}% "
                f"({self._format_bytes(downloaded)} / {self._format_bytes(total)})"
            ),
        )

    def _update_task(
        self,
        task_id: str,
        *,
        status: Optional[Literal["pending", "downloading", "cancelling", "cancelled", "completed", "failed"]] = None,
        progress: Optional[float] = None,
        downloaded_bytes: Optional[int] = None,
        total_bytes: Optional[int] = None,
        message: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return
            if task.status in {"cancelling", "cancelled"} and status != "cancelled":
                return

            if status is not None:
                task.status = status
            if progress is not None:
                task.progress = max(0.0, min(1.0, progress))
            if downloaded_bytes is not None:
                task.downloaded_bytes = max(0, downloaded_bytes)
            if total_bytes is not None:
                task.total_bytes = max(0, total_bytes)
            if message is not None:
                task.message = message
            if error is not None:
                task.error = error
            task.updated_at = self._now()
        self._publish_status(task_id)

    def _publish_status(self, task_id: str, force: bool = False) -> None:
        task = self.get_task(task_id)
        if task:
            self._events.publish(
                lambda: {"success": True, "tasks": [item.model_dump(mode="json") for item in self.list_tasks()]},
                key=task_id, state=task.status, force=force,
            )

    @staticmethod
    def _normalize_repo_id(model_id: str) -> str:
        return model_id

    def _validate_model_id(self, engine: str, model_id: str, compute_backend: ModelComputeBackend = "gpu") -> str:
        if model_id in CPU_MODEL_NAMES and compute_backend != "cpu":
            raise ValueError(f"{CPU_MODEL_NAMES.get(model_id, model_id)} 量化 ONNX 模型僅支援 CPU（Sherpa-ONNX）")
        if compute_backend == "cpu":
            if model_id not in SHERPA_CPU_BUNDLES:
                raise ValueError(f"CPU / sherpa-onnx 不支援此模型: {model_id}")
            expected_engine = SHERPA_CPU_ENGINES[model_id]
            if engine != expected_engine:
                raise ValueError(f"CPU 模型 {model_id} 必須使用引擎 {expected_engine}，不是 {engine}")
            return model_id
        if engine == "qwen3-asr":
            if model_id not in SUPPORTED_QWEN3_MODELS:
                raise ValueError(f"不支援的 Qwen3-ASR 模型: {model_id}")
            return model_id

        if engine == "sensevoice":
            if model_id not in SUPPORTED_SENSEVOICE_MODELS:
                raise ValueError(f"不支援的 SenseVoice 模型: {model_id}")
            return model_id

        if engine == "parakeet-ctc-ja":
            if model_id not in SUPPORTED_PARAKEET_MODELS:
                raise ValueError(f"不支援的 NVIDIA Parakeet 模型: {model_id}")
            return model_id

        raise ValueError(f"不支援的引擎: {engine}")

    async def start_download(self, engine: str, model_id: str, compute_backend: ModelComputeBackend = "gpu") -> str:
        """建立下載任務並背景執行"""
        normalized_model_id = self._validate_model_id(engine, model_id, compute_backend)
        if (getattr(sys, "frozen", False) and compute_backend == "cpu"
                and normalized_model_id in CPU_MODEL_NAMES):
            profile = get_packaged_runtime_profile()
            python = resolve_profile_python(profile, "cpu")
            if python and not runtime_contains_model(Path(python).parent, normalized_model_id):
                raise ValueError(cpu_model_runtime_update_message(profile, normalized_model_id))
        task_id = str(uuid.uuid4())
        now = self._now()

        task = ModelDownloadTask(
            task_id=task_id,
            engine=engine,  # type: ignore[arg-type]
            model_id=normalized_model_id,
            compute_backend=compute_backend,
            status="pending",
            progress=0.0,
            message="任務已建立",
            created_at=now,
            updated_at=now,
        )

        model_key = (compute_backend, self._normalize_repo_id(normalized_model_id))
        with self._lock:
            old_task_id = self._model_workers.get(model_key)
            old_task = self._tasks.get(old_task_id)
            old_event = self._cancel_events.get(old_task_id)
            stopping = (old_task is not None and old_task.status in {"cancelling", "cancelled"}) or (
                old_event is not None and old_event.is_set()
            )
            old_worker = self._workers.get(old_task_id) if stopping else None

        # Do not hold the threading lock or cancel the old worker while waiting.
        # This reference stays awaitable even if its finally removes it meanwhile.
        if old_worker is not None:
            await asyncio.wait({old_worker}, timeout=WORKER_STOP_TIMEOUT_SECONDS)

        with self._lock:
            if model_key in self._model_workers:
                raise ValueError("上一次下載仍在停止中，請稍後再試")
            self._model_workers[model_key] = task_id
            self._tasks[task_id] = task

        cancel_event = Event()
        worker = asyncio.create_task(self._run_download_task(task_id, engine, normalized_model_id, compute_backend, cancel_event))
        with self._lock:
            self._cancel_events[task_id] = cancel_event
            self._workers[task_id] = worker
        self._publish_status(task_id, True)
        return task_id

    def _maybe_trigger_ja_punct_addon(self, model_name: str) -> bool:
        if ASR_MODEL_CAPABILITIES.get(model_name, {}).get("emits_punctuation") is not False:
            return False

        try:
            from backend.api.config import get_config_manager

            if get_config_manager().get_config().get("translation", {}).get("ja_punct_enabled") is False:
                return False
        except Exception:
            logger.debug("Could not read Japanese punctuation settings; using the default", exc_info=True)

        try:
            if is_installed():
                return False
            status = ja_punct_addon_installer.begin()
            if status["state"] == "error":
                logger.warning("Japanese punctuation addon could not start for %s: %s", model_name, status["error"])
                return False
            logger.info("Requested Japanese punctuation addon installation for %s", model_name)
            return True
        except Exception:
            logger.warning("Could not start Japanese punctuation addon for %s", model_name, exc_info=True)
            return False

    async def _run_download_task(self, task_id: str, engine: str, model_id: str, compute_backend: ModelComputeBackend, cancel_event: Event) -> None:
        """執行單一下載任務"""
        download_logger = configure_dedicated_file_logger("model.download", "model_download")
        source = (SHERPA_RELEASE_ROOT if compute_backend == "cpu" and model_id not in PINNED_HF_DOWNLOADS
                  else "Hugging Face" if compute_backend == "cpu" or engine != "sensevoice"
                  else "ModelScope")
        download_logger.info("Starting task=%s backend=%s engine=%s model=%s source=%s",
                             task_id, compute_backend, engine, model_id, source)
        try:
            if cancel_event.is_set():
                raise asyncio.CancelledError
            self._update_task(task_id, status="downloading", progress=0.05, message="準備下載")
            if compute_backend == "cpu":
                await self._download_sherpa_archive(task_id, model_id, cancel_event)
            elif engine == "sensevoice":
                await self._download_sensevoice_from_modelscope(task_id, model_id, cancel_event)
            else:
                repo_id = self._normalize_repo_id(model_id)
                await self._download_from_hf(task_id, repo_id, cancel_event)
            if cancel_event.is_set():
                raise asyncio.CancelledError
            self._update_task(task_id, status="completed", progress=1.0, message="下載完成")
            download_logger.info("Completed task=%s model=%s", task_id, model_id)
        except (asyncio.CancelledError, InterruptedError):
            self._update_task(task_id, status="cancelled", message="下載已取消", error=None)
            download_logger.info("Cancelled task=%s model=%s", task_id, model_id)
        except Exception as e:
            logger.exception("模型下載失敗 task_id=%s", task_id)
            download_logger.exception("Failed task=%s backend=%s model=%s source=%s",
                                      task_id, compute_backend, model_id, source)
            if cancel_event.is_set():
                self._update_task(task_id, status="cancelled", message="下載已取消")
            else:
                self._update_task(task_id, status="failed", message="下載失敗", error=str(e))
        else:
            if ASR_MODEL_CAPABILITIES.get(model_id, {}).get("emits_punctuation") is False:
                await asyncio.to_thread(self._maybe_trigger_ja_punct_addon, model_id)
        finally:
            with self._lock:
                self._workers.pop(task_id, None)
                self._cancel_events.pop(task_id, None)
                model_key = (compute_backend, self._normalize_repo_id(model_id))
                if self._model_workers.get(model_key) == task_id:
                    self._model_workers.pop(model_key)

    async def _download_sherpa_archive(self, task_id: str, model_id: str, cancel_event: Event) -> None:
        bundle, required_paths = SHERPA_CPU_BUNDLES[model_id]
        model_root = ensure_model_storage() / "sherpa-onnx"
        target = (model_root / bundle).resolve()
        if model_id in PINNED_HF_DOWNLOADS:
            label = "Haas-ja v1.5 MatMul INT8" if model_id == HAAS_MODEL_ID else CPU_MODEL_NAMES.get(model_id, model_id)
            self._update_task(task_id, progress=0.15, message=f"正在從 Hugging Face 下載 {label}")
            await asyncio.to_thread(self._download_pinned_files, model_id, task_id, target, required_paths, cancel_event)
            self._update_task(task_id, progress=0.95, message=f"sherpa-onnx model ready: {target}")
            return
        archive = (model_root / f"{bundle}.tar.bz2").resolve()

        def blocking_download() -> None:
            if target.exists() and all((target / name).exists() for name in required_paths):
                return
            partial = archive.with_name(archive.name + '.part')
            HttpDownloader(
                progress=lambda done, total: self._update_byte_progress(task_id, done, total, "下載中（4 連線）"),
                cancel_event=cancel_event,
            ).download(f"{SHERPA_RELEASE_ROOT}/{archive.name}", partial)
            partial.replace(archive)
            with tarfile.open(archive, "r:bz2") as model_archive:
                for member in model_archive.getmembers():
                    extracted = (model_root / member.name).resolve()
                    try:
                        extracted.relative_to(model_root.resolve())
                    except ValueError as exc:
                        raise RuntimeError(f"Unsafe path in sherpa model archive: {member.name}") from exc
                    if member.issym() or member.islnk():
                        raise RuntimeError(f"Links are not allowed in sherpa model archive: {member.name}")
                model_archive.extractall(model_root, filter="data")
            archive.unlink(missing_ok=True)
            missing = [name for name in required_paths if not (target / name).exists()]
            if missing:
                raise RuntimeError(f"Incomplete sherpa model archive; missing: {', '.join(missing)}")

        self._update_task(task_id, progress=0.15, message="Downloading sherpa-onnx INT8 model")
        await asyncio.to_thread(blocking_download)
        self._update_task(task_id, progress=0.95, message=f"sherpa-onnx model ready: {target}")

    def _pinned_hash_matches(self, path: Path, expected: str, cancel_event: Event) -> bool:
        digest = hashlib.sha256()
        with path.open("rb") as source:
            while True:
                self._check_cancelled(cancel_event)
                block = source.read(4 * 1024 * 1024)
                if not block:
                    break
                digest.update(block)
        return digest.hexdigest() == expected

    def _stage_pinned_update(self, installed: Path, partial: Path, size: int,
                             expected: str, cancel_event: Event) -> bool:
        if installed.stat().st_size != size or not self._pinned_hash_matches(installed, expected, cancel_event):
            return False
        partial.unlink(missing_ok=True)
        try:
            os.link(installed, partial)
        except OSError:
            shutil.copy2(installed, partial)
            if not self._pinned_hash_matches(partial, expected, cancel_event):
                partial.unlink()
                return False
        return True

    def _download_pinned_files(self, model_id: str, task_id: str, target: Path,
                             required_paths: tuple[str, ...], cancel_event: Event) -> None:
        self._check_cancelled(cancel_event)
        repo, revision, files = PINNED_HF_DOWNLOADS[model_id]
        label = CPU_MODEL_NAMES.get(model_id, model_id)
        # Bundle-specific tombstones are safe to retry without touching other models.
        # This worker owns the bundle; filesystem cleanup must stay outside the lock.
        for stale in target.parent.glob(f".deleted-{target.name}-*"):
            self._cleanup_pinned_tombstone(stale, label)
        self._cleanup_old_pinned_staging(target, revision, label)
        updating = self._pinned_update_available(target, model_id)
        if not updating and self._has_required_paths(target, required_paths, model_id=model_id):
            return
        # A stable revision-specific sibling preserves contiguous prefixes on retry.
        # Only the exact final bundle name is visible to list_downloaded_models.
        staging = target.with_name(f".{target.name}.{revision}.partial")
        staging.mkdir(parents=True, exist_ok=True)
        total = sum(size for _, size, _ in files)
        completed = 0
        reported = 0
        progress_lock = Lock()

        def report_progress(done: int, _total: int) -> None:
            nonlocal reported
            with progress_lock:
                reported = max(reported, completed + min(done, size))
                self._update_byte_progress(task_id, reported, total, "下載中")

        for name, size, expected in files:
            self._check_cancelled(cancel_event)
            relative = PureWindowsPath(name)
            if relative.anchor or ".." in name:
                raise ValueError(f"Invalid pinned file name: {name}")
            name = relative.as_posix()
            partial = staging / name
            partial.parent.mkdir(parents=True, exist_ok=True)
            if partial.is_symlink():
                partial.unlink()
            if updating:
                self._update_byte_progress(task_id, completed, total, "正在檢查已下載的檔案")
            verified = False
            if partial.is_file():
                info = partial.stat()
                if info.st_size == size and (updating or info.st_nlink == 1):
                    verified = self._pinned_hash_matches(partial, expected, cancel_event)
                # Never resume a write through a link to the live install.
                if not verified and (info.st_nlink > 1 or info.st_size >= size):
                    partial.unlink()
            if verified or (updating and self._stage_pinned_update(
                    target / name, partial, size, expected, cancel_event)):
                completed += size
                self._update_byte_progress(task_id, completed, total, "正在檢查已下載的檔案")
                continue
            HttpDownloader(progress=report_progress, cancel_event=cancel_event).download(
                f"https://huggingface.co/{repo}/resolve/{revision}/{name}", partial)
            self._check_cancelled(cancel_event)
            actual_size = partial.stat().st_size
            if actual_size != size:
                partial.unlink(missing_ok=True)
                raise RuntimeError(f"{label} 檔案大小不符：{name}，預期 {size} 位元組，實際 {actual_size} 位元組")
            if not self._pinned_hash_matches(partial, expected, cancel_event):
                partial.unlink(missing_ok=True)
                raise RuntimeError(f"{label} SHA-256 驗證失敗：{name}，請重新下載")
            completed += size
            self._update_byte_progress(task_id, completed, total, "下載中")
        if not self._has_required_paths(staging, required_paths, model_id=model_id, allow_legacy=False):
            raise RuntimeError(f"{label} 暫存模型資料夾缺少必要檔案或無法存取，請重新下載")
        # Serialize publication with cancel() and the existing active-worker guard.
        tombstone = None
        with self._lock:
            self._check_cancelled(cancel_event)
            if target.exists():
                tombstone = target.with_name(f".deleted-{target.name}-{uuid.uuid4().hex}")
                try:
                    target.rename(tombstone)
                except OSError as exc:
                    if updating:
                        raise RuntimeError("模型檔案正在使用中，請先停止語音辨識後再更新") from exc
                    raise
            try:
                staging.rename(target)
            except OSError:
                if tombstone is not None:
                    tombstone.rename(target)
                raise
        # Never restore a tombstone after cleanup starts: it may be incomplete.
        if tombstone is not None:
            self._cleanup_pinned_tombstone(tombstone, label)
        if model_id in SUPPORTED_QWEN3_MODELS:
            for suffix in (".tar.bz2", ".tar.bz2.part"):
                archive = target.with_name(target.name + suffix)
                try:
                    archive.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not remove obsolete archive: %s", archive, exc_info=True)

    def _cleanup_old_pinned_staging(self, target: Path, revision: str, label: str) -> None:
        current = target.with_name(f".{target.name}.{revision}.partial")
        for stale in target.parent.glob(f".{target.name}.*.partial"):
            if stale != current:
                self._cleanup_pinned_tombstone(stale, label)

    @staticmethod
    def _cleanup_pinned_tombstone(tombstone: Path, label: str) -> None:
        try:
            shutil.rmtree(tombstone)
        except OSError:
            logger.warning("無法清除 %s 舊模型資料夾：%s", label, tombstone, exc_info=True)

    async def _download_from_hf(self, task_id: str, repo_id: str, cancel_event: Event) -> None:
        """Download a Hugging Face model with byte-based progress."""
        self._update_task(task_id, progress=0.15, message="初始化 HuggingFace 下載")
        state = {"total": 0, "blob_dir": None}

        def blocking_download():
            self._check_cancelled(cancel_event)
            from huggingface_hub import HfApi

            cache_dir = get_huggingface_hub_cache()
            cache_dir.mkdir(parents=True, exist_ok=True)
            repo_cache = cache_dir / f"models--{repo_id.replace('/', '--')}"
            state["blob_dir"] = repo_cache / "blobs"
            info = HfApi().model_info(repo_id, files_metadata=True)
            state["total"] = sum(int(sibling.size or 0) for sibling in info.siblings)
            prefetch_large_files(repo_id, info, cache_dir, cancel_event=cancel_event)
            return self._snapshot_download(cancel_event,
                repo_id=repo_id,
                max_workers=4,
                cache_dir=str(cache_dir),
                resume_download=True,
                local_files_only=False,
            )

        download = asyncio.create_task(asyncio.to_thread(blocking_download))
        while not download.done():
            total = state["total"]
            blob_dir = state["blob_dir"]
            if total > 0 and isinstance(blob_dir, Path):
                downloaded = min(total, await asyncio.to_thread(self._directory_size, blob_dir))
                self._update_byte_progress(task_id, downloaded, total, "下載中")
            await asyncio.sleep(0.5)
        path = await download
        self._update_task(task_id, progress=0.95, message=f"模型已快取至 {path}")

    @staticmethod
    def _check_cancelled(cancel_event: Event) -> None:
        if cancel_event.is_set():
            raise InterruptedError("Download cancelled")

    @staticmethod
    def _stop_download_process(process) -> None:
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(process.pid)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW, timeout=5,
                )
            except (OSError, subprocess.TimeoutExpired):
                process.kill()
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)

    def _run_download_process(self, command, cancel_event: Event, *, env=None, timeout=1800) -> str:
        self._check_cancelled(cancel_event)
        env = dict(os.environ if env is None else env)
        env["PYTHONIOENCODING"] = "utf-8"
        # Files avoid pipe backpressure even when the SDK writes verbose logs.
        with tempfile.TemporaryFile() as output:
            process = subprocess.Popen(
                command, cwd=str(get_app_root()), env=env,
                stdout=output, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                start_new_session=os.name != "nt",
            )
            deadline = time.monotonic() + timeout
            try:
                while process.poll() is None:
                    self._check_cancelled(cancel_event)
                    if time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(command, timeout)
                    cancel_event.wait(0.5)
                self._check_cancelled(cancel_event)
            finally:
                if process.poll() is None:
                    self._stop_download_process(process)
            output.seek(0)
            result = output.read().decode("utf-8", errors="replace")
            if process.returncode != 0:
                raise RuntimeError(f"Model download failed: {result}")
            return result

    def _snapshot_download(self, cancel_event: Event, **kwargs) -> str:
        from huggingface_hub import snapshot_download

        self._check_cancelled(cancel_event)
        path = snapshot_download(**kwargs)
        self._check_cancelled(cancel_event)
        return path

    def cancel(self, task_id: str) -> ModelDownloadTask:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                raise KeyError(task_id)
            if task.status not in {"pending", "downloading", "cancelling"}:
                return copy.deepcopy(task)
            task.status = "cancelling"
            task.message = "正在取消下載"
            task.updated_at = self._now()
            event = self._cancel_events.get(task_id)
            if event:
                # Keep the coroutine alive until its thread/process has exited.
                event.set()
            result = copy.deepcopy(task)
        self._publish_status(task_id, True)
        return result

    async def _download_sensevoice_from_modelscope(self, task_id: str, model_id: str, cancel_event: Event) -> None:
        self._update_task(task_id, progress=0.15, message="Preparing ModelScope download")

        def blocking_download():
            cache_dir = self._get_modelscope_cache_dir()
            cache_dir.mkdir(parents=True, exist_ok=True)
            self._check_cancelled(cancel_event)
            python_exe = self._resolve_sensevoice_download_python(cancel_event)
            script = (
                "from funasr import AutoModel\n"
                f"AutoModel(model={model_id!r}, trust_remote_code=True, device='cpu', disable_update=True)\n"
            )
            env = dict(os.environ)
            env["MODELSCOPE_CACHE"] = str(cache_dir)
            env["MODELSCOPE_DOWNLOAD_PARALLEL_WORKERS"] = "4"
            env["MODELSCOPE_DOWNLOAD_PARALLELS"] = "4"
            env["MODELSCOPE_DOWNLOAD_PARALLEL_THRESHOLD_MB"] = "16"
            marker = self._get_modelscope_download_marker(model_id)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
            # Keep the marker on failure/cancellation (including process exit).
            # Only successful SDK completion makes manager-owned downloads visible.
            self._run_download_process([python_exe, "-c", script], cancel_event, env=env)
            marker.unlink()
            self._check_cancelled(cancel_event)
            return next(
                (path for path in self._get_modelscope_model_dirs(model_id) if path.is_dir()),
                self._get_modelscope_model_dir(model_id),
            )

        self._check_cancelled(cancel_event)
        self._update_task(task_id, message="Downloading from ModelScope")

        path = await asyncio.to_thread(blocking_download)
        self._update_task(task_id, progress=0.95, message=f"SenseVoice model downloaded: {path}")

    def get_task(self, task_id: str) -> Optional[ModelDownloadTask]:
        with self._lock:
            task = self._tasks.get(task_id)
            return copy.deepcopy(task) if task else None

    def list_tasks(self) -> List[ModelDownloadTask]:
        with self._lock:
            tasks = [copy.deepcopy(t) for t in self._tasks.values()]
        tasks.sort(key=lambda t: t.created_at, reverse=True)
        return tasks

    def _get_hf_cache_dir(self) -> Path:
        return get_huggingface_hub_cache()

    def _get_modelscope_cache_dir(self) -> Path:
        return get_modelscope_cache()

    def _get_modelscope_model_dir(self, repo_id: str) -> Path:
        namespace, name = repo_id.split("/", 1)
        return (self._get_modelscope_cache_dir() / "models" / namespace / name).resolve()

    def _get_modelscope_model_dirs(self, repo_id: str) -> List[Path]:
        namespace, name = repo_id.split("/", 1)
        cache_dir = self._get_modelscope_cache_dir()
        return [
            (cache_dir / "models" / namespace / name).resolve(),
            (cache_dir / namespace / name).resolve(),
        ]

    def _resolve_sensevoice_download_python(self, cancel_event: Event) -> str:
        app_root = get_app_root()
        candidates = [
            app_root / "_runtime" / "python.exe",
            app_root / "build-runtime-cache" / "cuda-runtime" / "python.exe",
            app_root / "build-runtime-cache" / "cpu-runtime" / "python.exe",
            app_root / "build-runtime-cache" / "rocm-runtime" / "python.exe",
            *([] if getattr(sys, "frozen", False) else [Path(sys.executable)]),
        ]
        for candidate in candidates:
            if not candidate.exists():
                continue
            try:
                self._run_download_process(
                    [str(candidate), "-c", "import funasr"], cancel_event, timeout=60,
                )
            except RuntimeError:
                continue
            return str(candidate)
        raise RuntimeError("No Python runtime with FunASR is available for SenseVoice download")

    def _directory_size(self, path: Path) -> int:
        size_bytes = 0
        try:
            for root, _, files in os.walk(path):
                for file_name in files:
                    fp = Path(root) / file_name
                    try:
                        size_bytes += fp.stat().st_size
                    except OSError:
                        continue
        except OSError:
            pass
        return size_bytes

    @staticmethod
    def _legacy_directory_size(path: Path, *, reject_links=False) -> int:
        size = 0
        root = path.resolve(strict=True) if reject_links else None
        pending = [path]
        while pending:
            directory = pending.pop()
            if _is_link(os.lstat(directory)):
                raise _LegacyLinkError
            with os.scandir(directory) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    if _is_link(info):
                        # HF snapshots reference blobs already counted as regular files.
                        if root is None:
                            continue
                        if (not stat.S_ISLNK(info.st_mode)
                                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_DIRECTORY):
                            raise _LegacyLinkError
                        try:
                            target = Path(os.path.realpath(entry.path, strict=True))
                        except FileNotFoundError:
                            # A dangling file link (its blob already removed by an interrupted
                            # cleanup) points at nothing; unlinking it cannot touch other files.
                            continue
                        except OSError as exc:
                            raise _LegacyLinkError from exc
                        if not target.is_relative_to(root) or not target.is_file():
                            raise _LegacyLinkError
                    elif stat.S_ISDIR(info.st_mode):
                        pending.append(Path(entry.path))
                    elif stat.S_ISREG(info.st_mode):
                        size += info.st_size
        return size

    def list_legacy_models(self) -> List[dict]:
        storage = get_model_storage_root()
        models = []
        for key, (kind, label, path) in _legacy_targets(storage).items():
            manual = False
            try:
                paths = list(_legacy_paths(storage, path))
                if not paths:
                    continue
                size = 0
                for item in paths:
                    info = _check_legacy_directory(storage, item, archive=kind == "archive")
                    size += info.st_size if kind == "archive" else self._legacy_directory_size(item)
            except _LegacyLinkError:
                # For a linked cache, probe only the fixed name, never size its contents.
                try:
                    info = os.lstat(path)
                except OSError:
                    continue
                expected = stat.S_ISREG if kind == "archive" else stat.S_ISDIR
                if not _is_link(info) and not expected(info.st_mode):
                    continue
                manual = True
                size = None
                label += "（此路徑是連結，請手動刪除）"
            except (OSError, ValueError, RuntimeError):
                continue
            models.append(dict(id=key, kind=kind, label=label, size_bytes=size, manual_only=manual))
        return models

    def delete_legacy_models(self, ids: List[str]) -> List[dict]:
        results = []
        pending = []
        with self._lock:
            if self._model_workers:
                raise LegacyDownloadActiveError("模型下載中，請等待下載結束後再刪除舊模型。")
            storage = get_model_storage_root()
            targets = _legacy_targets(storage)
            for key in ids:
                result = {"id": key, "status": "error"}
                results.append(result)
                if key not in targets:
                    result["message"] = "不允許刪除此模型"
                    continue
                kind, _, path = targets[key]
                try:
                    paths = list(_legacy_paths(storage, path))
                    if not paths:
                        raise FileNotFoundError
                    for path in paths:
                        _check_legacy_directory(storage, path, archive=kind == "archive")
                        if kind not in ("archive", "retry"):
                            self._legacy_directory_size(path, reject_links=True)
                    for path in paths:
                        if kind == "archive":
                            path.unlink()
                        else:
                            if kind != "retry":
                                tombstone = path.with_name(f".deleted-legacy-{path.name}-{uuid.uuid4().hex}")
                                path.rename(tombstone)
                                path = tombstone
                            pending.append((result, path))
                    result["status"] = "deleted"
                except FileNotFoundError:
                    result["status"] = "not_found"
                except (OSError, ValueError, RuntimeError):
                    result["message"] = "無法移除，請檢查連結與存取權限。"

        for result, tombstone in pending:
            try:
                _check_legacy_directory(storage, tombstone)
                self._legacy_directory_size(tombstone, reject_links=True)
                # rmtree unlinks snapshot symlinks without following them to their targets.
                shutil.rmtree(tombstone)
            except (OSError, ValueError, RuntimeError):
                result["status"] = "error"
                result["message"] = "未能完全清除，請檢查連結與存取權限後重試。"
        return results

    def get_storage_info(self) -> dict:
        root = ensure_model_storage()
        default_root = (get_app_root() / "models" / "huggingface").resolve()
        return {
            "storage_path": str(root),
            "hub_cache_path": str(root / "hub"),
            "modelscope_cache_path": str(root / "modelscope"),
            "sherpa_onnx_path": str(root / "sherpa-onnx"),
            "is_default": root == default_root,
        }

    def open_storage_folder(self) -> Path:
        root = ensure_model_storage()
        if os.name != "nt" or not hasattr(os, "startfile"):
            raise RuntimeError("目前只支援在 Windows 開啟模型資料夾")
        os.startfile(str(root))
        return root

    def delete_model(self, engine: str, model_id: str, compute_backend: ModelComputeBackend = "gpu") -> Path:
        normalized_model_id = self._validate_model_id(engine, model_id, compute_backend)
        model_key = (compute_backend, self._normalize_repo_id(normalized_model_id))
        tombstones = []
        # Serialize the active-worker check and renames with start_download's claim.
        # Cleanup can run outside the lock: new downloads use the original paths.
        with self._lock:
            if model_key in self._model_workers:
                raise ValueError("Cannot delete a model while its download is active")
            if compute_backend == "cpu":
                bundle, _ = SHERPA_CPU_BUNDLES[normalized_model_id]
                cache_root = (get_model_storage_root() / "sherpa-onnx").resolve()
                candidates = [cache_root / bundle]
                if normalized_model_id in PINNED_HF_DOWNLOADS:
                    candidates.append(cache_root / f".{bundle}.{PINNED_HF_DOWNLOADS[normalized_model_id][1]}.partial")
            elif engine == "sensevoice":
                cache_root = self._get_modelscope_cache_dir().resolve()
                candidates = self._get_modelscope_model_dirs(normalized_model_id)
            else:
                repo_id = self._normalize_repo_id(normalized_model_id)
                cache_root = self._get_hf_cache_dir().resolve()
                candidates = [cache_root / f"models--{repo_id.replace('/', '--')}"]

            repo_dirs = []
            for repo_dir in candidates:
                try:
                    repo_dir.resolve().relative_to(cache_root)
                except ValueError as exc:
                    raise ValueError("Model path is outside the cache directory") from exc
                if repo_dir.is_symlink():
                    raise ValueError("Refusing to delete a symlink model directory")
                if repo_dir.exists():
                    repo_dirs.append(repo_dir)
            if not repo_dirs:
                raise FileNotFoundError(f"Model is not downloaded: {model_id}")

            try:
                for repo_dir in repo_dirs:
                    tombstone = repo_dir.with_name(f".deleted-{uuid.uuid4().hex}")
                    repo_dir.rename(tombstone)
                    tombstones.append((repo_dir, tombstone))
            except OSError:
                for repo_dir, tombstone in reversed(tombstones):
                    tombstone.rename(repo_dir)
                raise
            if compute_backend == "gpu" and engine == "sensevoice":
                self._get_modelscope_download_marker(normalized_model_id).unlink(missing_ok=True)

        # Never restore a tombstone after cleanup starts: it may be incomplete.
        if compute_backend == "cpu" and normalized_model_id in PINNED_HF_DOWNLOADS:
            self._cleanup_old_pinned_staging(
                candidates[0], PINNED_HF_DOWNLOADS[normalized_model_id][1], normalized_model_id)
        for _, tombstone in tombstones:
            shutil.rmtree(tombstone)
        return repo_dirs[0]

    def list_downloaded_models(self) -> List[DownloadedModelInfo]:
        """列出 HuggingFace 快取中的指定模型"""
        models: List[DownloadedModelInfo] = []

        sherpa_root = get_model_storage_root() / "sherpa-onnx"
        for model_id, (bundle, required_paths) in SHERPA_CPU_BUNDLES.items():
            model_dir = sherpa_root / bundle
            if self._has_required_paths(model_dir, required_paths, model_id=model_id):
                engine = SHERPA_CPU_ENGINES[model_id]
                models.append(DownloadedModelInfo(
                    engine=engine, model_id=model_id, repo_id=bundle,
                    compute_backend="cpu",
                    update_available=self._pinned_update_available(model_dir, model_id),
                    size_bytes=self._directory_size(model_dir), cache_path=str(model_dir),
                ))

        for model_id in sorted(SUPPORTED_SENSEVOICE_MODELS):
            if self._get_modelscope_download_marker(model_id).exists():
                continue
            for model_dir in self._get_modelscope_model_dirs(model_id):
                # ModelScope ships SenseVoiceSmall weights as model.pt.
                if not model_dir.is_dir() or not any(
                    (model_dir / name).is_file() for name in ("model.pt", "model.bin")
                ):
                    continue
                models.append(
                    DownloadedModelInfo(
                        engine="sensevoice",
                        model_id=model_id,
                        repo_id=model_id,
                        compute_backend="gpu",
                        size_bytes=self._directory_size(model_dir),
                        cache_path=str(model_dir),
                    )
                )
                break

        # 優先使用 huggingface_hub 的 cache 掃描
        try:
            from huggingface_hub import scan_cache_dir

            cache = scan_cache_dir(str(self._get_hf_cache_dir()))
            for repo in cache.repos:
                repo_id = repo.repo_id
                size_bytes = int(getattr(repo, "size_on_disk", 0) or 0)
                cache_path = str(getattr(repo, "repo_path", ""))
                if any(part.startswith(".deleted-") for part in Path(cache_path).parts):
                    continue

                if repo_id in SUPPORTED_QWEN3_MODELS:
                    models.append(
                        DownloadedModelInfo(
                            engine="qwen3-asr",
                            model_id=repo_id,
                            repo_id=repo_id,
                            compute_backend="gpu",
                            size_bytes=size_bytes,
                            cache_path=cache_path,
                        )
                    )
                elif repo_id in SUPPORTED_PARAKEET_MODELS:
                    models.append(
                        DownloadedModelInfo(
                            engine="parakeet-ctc-ja",
                            model_id=repo_id,
                            repo_id=repo_id,
                            compute_backend="gpu",
                            size_bytes=size_bytes,
                            cache_path=cache_path,
                        )
                    )
            models.sort(key=lambda m: (m.engine, m.model_id))
            return models
        except Exception as e:
            logger.warning("scan_cache_dir 失敗，回退檔案系統掃描: %s", e)

        # 回退：直接掃描資料夾名稱
        cache_dir = self._get_hf_cache_dir()
        if not cache_dir.exists():
            return models

        for item in cache_dir.iterdir():
            if not item.is_dir() or not item.name.startswith("models--"):
                continue

            folder_name = item.name.replace("models--", "")
            repo_id = folder_name.replace("--", "/")

            size_bytes = 0
            try:
                for root, _, files in os.walk(item):
                    for file_name in files:
                        fp = Path(root) / file_name
                        try:
                            size_bytes += fp.stat().st_size
                        except OSError:
                            continue
            except OSError:
                pass

            if repo_id in SUPPORTED_QWEN3_MODELS:
                models.append(
                    DownloadedModelInfo(
                        engine="qwen3-asr",
                        model_id=repo_id,
                        repo_id=repo_id,
                        compute_backend="gpu",
                        size_bytes=size_bytes,
                        cache_path=str(item),
                    )
                )
            elif repo_id in SUPPORTED_PARAKEET_MODELS:
                models.append(
                    DownloadedModelInfo(
                        engine="parakeet-ctc-ja",
                        model_id=repo_id,
                        repo_id=repo_id,
                        compute_backend="gpu",
                        size_bytes=size_bytes,
                        cache_path=str(item),
                    )
                )
        models.sort(key=lambda m: (m.engine, m.model_id))
        return models


_download_manager_instance: Optional[ModelDownloadManager] = None


def get_model_download_manager() -> ModelDownloadManager:
    global _download_manager_instance
    if _download_manager_instance is None:
        _download_manager_instance = ModelDownloadManager()
    return _download_manager_instance
