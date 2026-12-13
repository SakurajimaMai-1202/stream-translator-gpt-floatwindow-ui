"""Download and safely install the optional sherpa-onnx CPU ASR runtime."""

from __future__ import annotations

import logging
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from backend.core.app_sync import StatusPublisher
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from backend.core.http_downloader import HttpDownloader
from backend.core.cpu_asr_runtime import engine_fingerprint, sidecar_engine_mismatch_message
from backend.config import settings
from backend.core.portable_paths import get_app_root, get_cpu_asr_runtime_path


logger = logging.getLogger(__name__)


REPOSITORY = "SakurajimaMai-1202/stream-translator-gpt-floatwindow-ui"
ASSET_TEMPLATE = "StreamTranslator-CPU-ASR-Sidecar-v{version}.zip"
@dataclass
class SidecarInstallState:
    status: str = "idle"
    progress: float = 0.0
    message: str = ""
    error: str = ""
    bytes_downloaded: int = 0
    bytes_total: int = 0
    asset_url: str = ""
    restart_required: bool = False
    healthy: bool = False
    health_error: str = ""


class CpuAsrSidecarManager(HttpDownloader):
    def __init__(self) -> None:
        self._events = StatusPublisher("cpu_asr_sidecar.status")
        self._lock = threading.Lock()
        # Serialises health checks: concurrent status polls run in worker threads.
        self._health_check_lock = threading.Lock()
        self._state = SidecarInstallState()
        self._worker: threading.Thread | None = None
        self._cancel = threading.Event()
        self._recovery_checked = False
        self._health_fingerprint: tuple[object, ...] | None = None
        self._health_result: tuple[bool, str, bool] = (False, "CPU ASR runtime is not installed", False)

    def status(self) -> dict[str, Any]:
        runtime = get_cpu_asr_runtime_path()
        with self._lock:
            if not self._recovery_checked and self._worker is None and runtime.with_name(f"{runtime.name}.backup").exists():
                self._worker = threading.Thread(
                    target=self._recover_on_first_use, daemon=True,
                    name="cpu-asr-sidecar-recovery",
                )
                self._worker.start()
            state = asdict(self._state)
            active = self._worker is not None and self._worker.is_alive()
            health = self._health_result
        # Validation belongs to the active worker; polls must not repeat it.
        healthy, health_error, engine_outdated = health if active else self._runtime_health(runtime)
        installed = (runtime / "python.exe").is_file()
        state.update({
            "installed": installed,
            "healthy": healthy,
            "health_error": health_error,
            "engine_outdated": installed and engine_outdated,
            "runtime_path": str(runtime),
            "version": self._version(),
            "asset_name": self._asset_name(),
        })
        return state

    def start(self, *, asset_url: str | None = None, sha256_url: str | None = None) -> dict[str, Any]:
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                if self._worker.name == "cpu-asr-sidecar-recovery":
                    raise RuntimeError("CPU ASR Runtime is restoring its previous backup; try again in a moment")
                raise RuntimeError("CPU ASR Runtime download or installation is already active")
            resolved_asset = asset_url or self._default_asset_url()
            resolved_sha = sha256_url or f"{resolved_asset}.sha256"
            self._cancel.clear()
            self._state = SidecarInstallState(
                status="starting", message="Preparing CPU ASR sidecar download", asset_url=resolved_asset
            )
            self._worker = threading.Thread(
                target=self._run,
                kwargs={"asset_url": resolved_asset, "sha256_url": resolved_sha},
                daemon=True,
                name="cpu-asr-sidecar-installer",
            )
            self._worker.start()
        return self.status()

    def cancel(self) -> dict[str, Any]:
        with self._lock:
            if self._worker is not None and self._worker.is_alive() and self._state.status != "installing":
                self._cancel.set()
                self._state.message = "Cancelling CPU ASR runtime download"
        self._publish_status(True)
        return self.status()

    def import_archive(self, archive_path: str) -> dict[str, Any]:
        """Install a user-supplied sidecar archive without network access."""
        archive = Path(os.path.expandvars(os.path.expanduser(str(archive_path or "").strip())))
        if not archive.is_absolute():
            archive = get_app_root() / archive
        archive = archive.resolve()
        if not archive.is_file():
            raise FileNotFoundError(f"CPU ASR Runtime 壓縮檔不存在: {archive}")
        if archive.suffix.lower() != ".zip":
            raise ValueError("CPU ASR Runtime 離線套件必須是 ZIP 檔案")
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                raise RuntimeError("CPU ASR Runtime 正在下載或安裝中")
            self._worker = threading.current_thread()
            self._cancel.clear()
            self._state = SidecarInstallState(
                status="verifying", progress=0.2, message="正在檢查離線 CPU ASR Runtime 套件"
            )
        self._publish_status(True)
        try:
            self._recover_runtime()
            with tempfile.TemporaryDirectory(prefix="stream-translator-cpu-asr-import-") as temporary:
                extracted = Path(temporary) / "extracted"
                extracted.mkdir()
                self._safe_extract(archive, extracted)
                self._set(status="installing", progress=0.65, message="正在安裝離線 CPU ASR Runtime")
                self._install(extracted)
            # Refresh health while this import still owns the runtime. Status
            # polls use the cache until the worker reservation is released.
            self._runtime_health(get_cpu_asr_runtime_path())
            self._set(
                status="completed", progress=1.0, message="離線 CPU ASR Runtime 已安裝",
                error="", restart_required=True,
            )
            return self.status()
        except Exception as exc:
            self._set(status="error", message="離線 CPU ASR Runtime 安裝失敗", error=str(exc))
            raise
        finally:
            with self._lock:
                self._worker = None

    def _set(self, **changes: Any) -> None:
        with self._lock:
            for key, value in changes.items():
                setattr(self._state, key, value)
        self._publish_status()

    def _publish_status(self, force: bool = False) -> None:
        self._events.publish(lambda: {"success": True, "data": self.status()}, state=self._state.status, force=force)

    def _version(self) -> str:
        return settings.APP_VERSION

    def _asset_name(self) -> str:
        return ASSET_TEMPLATE.format(version=self._version())

    def _default_asset_url(self) -> str:
        override = os.environ.get("STREAM_TRANSLATOR_CPU_ASR_SIDECAR_URL", "").strip()
        if override:
            return override
        version = self._version()
        return f"https://github.com/{REPOSITORY}/releases/download/v{version}/{self._asset_name()}"

    def _expected_sha256(self, url: str) -> str:
        with self._open_url(url) as response:
            text = response.read().decode("utf-8", errors="replace").strip()
        digest = text.split()[0].lower() if text else ""
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise RuntimeError("CPU ASR sidecar SHA-256 file is invalid")
        return digest

    @staticmethod
    def _runtime_fingerprint(runtime: Path) -> tuple[object, ...]:
        result: list[object] = [str(runtime)]
        package = Path('Lib/site-packages/stream_translator_gpt')
        result.extend((engine_fingerprint(runtime / package),
                       engine_fingerprint(Path(sys.executable).parent / '_runtime' / package)))
        for path in (runtime / "python.exe", runtime / "runtime-version.json"):
            try:
                stat = path.stat()
                result.extend((stat.st_size, stat.st_mtime_ns))
            except OSError:
                result.extend((None, None))
        return tuple(result)

    def _runtime_health(self, runtime: Path) -> tuple[bool, str, bool]:
        with self._health_check_lock:
            return self._check_runtime_health(runtime)

    def _check_runtime_health(self, runtime: Path) -> tuple[bool, str, bool]:
        mismatch = sidecar_engine_mismatch_message('cpu' if runtime.name == '_runtime' else '', 'cpu')
        runtime_fingerprint = self._runtime_fingerprint(runtime)
        _, sidecar_engine, main_engine, *_ = runtime_fingerprint
        fingerprint = (*runtime_fingerprint, mismatch)
        with self._lock:
            if fingerprint == self._health_fingerprint:
                return self._health_result
        try:
            if mismatch:
                raise RuntimeError(mismatch)
            self._validate_runtime(runtime)
            result = (True, "", False)
        except Exception as exc:
            logger.debug("CPU ASR Runtime 健康檢查失敗", exc_info=True)
            engine_outdated = (
                bool(mismatch)
                and sidecar_engine is not None
                and main_engine is not None
                and sidecar_engine != main_engine
            )
            result = (False, str(exc), engine_outdated)
        with self._lock:
            self._health_fingerprint = fingerprint
            self._health_result = result
        return result

    def _invalidate_health(self) -> None:
        with self._lock:
            self._health_fingerprint = None

    def _raise_if_cancelled(self) -> None:
        if self._cancel.is_set():
            raise InterruptedError("CPU ASR sidecar installation cancelled")

    def _sha256(self, path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while True:
                self._raise_if_cancelled()
                block = stream.read(1024 * 1024)
                if not block:
                    break
                digest.update(block)
        return digest.hexdigest()

    @staticmethod
    def _safe_extract(archive: Path, destination: Path) -> None:
        root = destination.resolve()
        with zipfile.ZipFile(archive) as bundle:
            for item in bundle.infolist():
                target = (root / item.filename).resolve()
                if target != root and root not in target.parents:
                    raise RuntimeError(f"Unsafe path in sidecar archive: {item.filename}")
            bundle.extractall(root)

    @staticmethod
    def _validate_runtime(runtime: Path) -> None:
        python = runtime / "python.exe"
        manifest_path = runtime / "runtime-version.json"
        if not python.is_file() or not manifest_path.is_file():
            raise RuntimeError("CPU ASR sidecar is missing python.exe or runtime-version.json")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("profile") != "cpu" or manifest.get("torch_backend") != "none":
            raise RuntimeError("CPU ASR sidecar manifest has an unexpected runtime profile")
        if not manifest.get("sherpa_onnx"):
            raise RuntimeError("CPU ASR sidecar manifest does not declare sherpa-onnx")
        result = subprocess.run(
            [
                str(python), "-I", "-c",
                "import glob, pathlib, sherpa_onnx, stream_translator_gpt.main, sys; "
                "from pathlib import Path; root=Path(sys.executable).resolve().parent; "
                "paths=[Path(pathlib.__file__).resolve(), Path(glob.__file__).resolve()]; "
                "assert all(root == p.parent or root in p.parents for p in paths), paths; "
                "print(sherpa_onnx.__version__)",
            ],
            cwd=str(runtime), capture_output=True, text=True, timeout=90,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if result.returncode != 0:
            raise RuntimeError(f"CPU ASR sidecar import validation failed: {result.stderr[-500:]}")

    def _recover_runtime(self) -> None:
        """Recover lazily under the caller's worker reservation, outside the lock."""
        self._restore_backup()
        with self._lock:
            self._recovery_checked = True

    def _recover_on_first_use(self) -> None:
        try:
            self._recover_runtime()
        except Exception:
            logger.warning("CPU ASR runtime backup recovery failed", exc_info=True)
        finally:
            try:
                self._runtime_health(get_cpu_asr_runtime_path())
                self._publish_status(True)
            finally:
                with self._lock:
                    # After a failure only an explicit start or import retries recovery.
                    self._recovery_checked = True
                    self._worker = None

    def _restore_backup(self) -> None:
        """Validate outside the state lock, then re-check before directory changes."""
        target = get_cpu_asr_runtime_path()
        backup = target.with_name(f"{target.name}.backup")
        while backup.exists():
            fingerprints = (self._runtime_fingerprint(target), self._runtime_fingerprint(backup))
            action = "keep"
            try:
                self._validate_runtime(target)
            except Exception:
                try:
                    self._validate_runtime(backup)
                    action = "restore"
                except Exception:
                    action = "quarantine"
            with self._lock:
                if not backup.exists():
                    return
                if fingerprints != (self._runtime_fingerprint(target), self._runtime_fingerprint(backup)):
                    continue
                if action == "quarantine":
                    quarantine = backup.with_name(f"{backup.name}.invalid-{time.time_ns()}")
                    backup.rename(quarantine)
                    logger.warning("Quarantined invalid CPU ASR runtime backup at %s", quarantine)
                elif action == "restore":
                    if target.exists():
                        shutil.rmtree(target)
                    backup.replace(target)
                    self._health_fingerprint = None
                return

    def _install(self, extracted: Path) -> None:
        runtime = extracted
        nested = extracted / "_runtime_cpu_asr"
        if nested.is_dir():
            runtime = nested
        self._validate_runtime(runtime)

        target = get_cpu_asr_runtime_path()
        if target.name == "_runtime":
            raise RuntimeError("The CPU package already contains its CPU ASR runtime")
        target.parent.mkdir(parents=True, exist_ok=True)
        backup = target.with_name(f"{target.name}.backup")
        self._recover_runtime()
        # Stage on the target filesystem so the final directory move is atomic.
        with tempfile.TemporaryDirectory(prefix=f"{target.name}.staging-", dir=target.parent) as temporary:
            staging = Path(temporary) / "runtime"
            shutil.copytree(runtime, staging)
            self._validate_runtime(staging)
            # An existing backup is only obsolete once a complete target and
            # fully validated replacement are available.
            if backup.exists():
                shutil.rmtree(backup)
            self._invalidate_health()
            try:
                if target.exists():
                    target.replace(backup)
                staging.replace(target)
                self._validate_runtime(target)
            except BaseException:
                if backup.exists():
                    if target.exists():
                        shutil.rmtree(target)
                    backup.replace(target)
                raise
            finally:
                self._invalidate_health()
            if backup.exists():
                shutil.rmtree(backup)

    def _run(self, *, asset_url: str, sha256_url: str) -> None:
        self._publish_status(True)
        try:
            self._recover_runtime()
            download_dir = get_cpu_asr_runtime_path().parent / ".downloads"
            download_dir.mkdir(parents=True, exist_ok=True)
            archive = download_dir / f"{self._asset_name()}.part"
            with tempfile.TemporaryDirectory(prefix="stream-translator-cpu-asr-") as temporary:
                temp = Path(temporary)
                self._download(asset_url, archive)
                self._raise_if_cancelled()
                self._set(status="verifying", message="Verifying SHA-256", progress=0.78)
                expected = self._expected_sha256(sha256_url)
                actual = self._sha256(archive)
                if actual != expected:
                    archive.unlink(missing_ok=True)
                    raise RuntimeError(f"CPU ASR sidecar SHA-256 mismatch: expected {expected}, got {actual}")
                extracted = temp / "extracted"
                extracted.mkdir()
                self._raise_if_cancelled()
                self._set(status="installing", message="Installing isolated CPU ASR runtime", progress=0.82)
                self._safe_extract(archive, extracted)
                self._install(extracted)
            archive.unlink(missing_ok=True)
            self._runtime_health(get_cpu_asr_runtime_path())
            self._set(
                status="completed", progress=1.0, message="CPU ASR runtime installed",
                error="", restart_required=True,
            )
        except InterruptedError:
            self._set(status="cancelled", message="CPU ASR runtime installation cancelled", error="")
        except Exception as exc:
            logger.debug("安裝 CPU ASR Runtime 失敗", exc_info=True)
            self._set(status="error", message="CPU ASR runtime installation failed", error=str(exc))
        finally:
            with self._lock:
                self._worker = None


cpu_asr_sidecar_manager = CpuAsrSidecarManager()
