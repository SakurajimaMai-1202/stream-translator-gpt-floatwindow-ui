"""Install the optional Japanese punctuation model from verified pinned files."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path

from backend.core.http_downloader import HttpDownloader
from backend.core.portable_paths import get_app_root

REPO_ID = "oboroge0/hayamimi-punct-ja-4class"
REVISION = "226c5d4a461ed368264881fc3e6637cbeb68055e"
PINNED_FILES = (
    ("quantized_ort/punct_4class.int8.onnx", 37174608, "8295f79d0e6c9b2ea8dd2276813a6e5fe121799aaf9a80def45456f28be41461"),
    ("hf/tokenizer.json", 6718593, "368d21a3ac020cf7795d4ebe1c7b66ab661fbded97c007250a828253905a803c"),
    ("hf/config.json", 1927, "3d1e627d05af93b1917c70a394cea39fa7f36be701d5ec3e43771f58af0eec86"),
)
TOTAL_SIZE = sum(size for _, size, _ in PINNED_FILES)
BUSY = {"downloading", "installing"}
SCRATCH_PREFIX = ".hayamimi-punct-ja-4class-"
logger = logging.getLogger(__name__)


class JaPunctAddonBusyError(RuntimeError):
    pass


class _VerificationError(RuntimeError):
    pass


def _remove_scratch(path: Path) -> None:
    # Windows antivirus may temporarily hold fresh downloads open.
    for _ in range(5):
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return
        time.sleep(0.5)


def install_directory() -> Path:
    return get_app_root() / "addons" / "hayamimi-punct-ja-4class"


def _manifest_files():
    return {name: {"size": size, "sha256": digest} for name, size, digest in PINNED_FILES}


def is_installed() -> bool:
    root = install_directory()
    try:
        manifest = json.loads((root / ".complete.json").read_text(encoding="utf-8"))
        return (
            manifest["repo_id"] == REPO_ID
            and manifest["revision"] == REVISION
            and manifest["files"] == _manifest_files()
            and all((root / name).is_file() and (root / name).stat().st_size == size
                    for name, size, _ in PINNED_FILES)
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False


def apply_ja_punct_addon_environment(env: dict[str, str]) -> None:
    env.pop("STREAM_TRANSLATOR_JA_PUNCT_DIR", None)
    if is_installed():
        env["STREAM_TRANSLATOR_JA_PUNCT_DIR"] = str(install_directory())


class JaPunctAddonInstaller:
    def __init__(self):
        self._lock = threading.RLock()
        self._state = "idle"
        self._progress = 0.0
        self._error = None

    def status(self):
        with self._lock:
            installed = is_installed()
            return {
                "installed": installed, "repo_id": REPO_ID, "revision": REVISION,
                "size_bytes": TOTAL_SIZE, "state": self._state,
                "progress": self._progress, "error": self._error,
                "path": str(install_directory()) if installed else None,
            }

    def _set(self, state, progress, error=None):
        with self._lock:
            self._state, self._progress, self._error = state, progress, error

    def _begin_install(self):
        if self._state in BUSY or is_installed():
            return False
        self._set("downloading", 0.0)
        return True

    def begin(self):
        with self._lock:
            if self._begin_install():
                try:
                    threading.Thread(target=self._install, daemon=True, name="ja-punct-addon-install").start()
                except RuntimeError:
                    self._set("error", 0.0, "無法啟動標點模型下載，請再試一次。")
            return self.status()

    def install(self):
        with self._lock:
            if not self._begin_install():
                return
        self._install()

    def _install(self):
        try:
            target = install_directory()
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and not is_installed():
                os.rename(target, target.with_name(f"{SCRATCH_PREFIX}removing-{uuid.uuid4().hex}"))
            for stale in target.parent.glob(f"{SCRATCH_PREFIX}*"):
                _remove_scratch(stale)
            temporary = Path(tempfile.mkdtemp(prefix=SCRATCH_PREFIX, dir=target.parent))
            try:
                completed = 0

                def progress(downloaded, total):
                    self._set("downloading", min(0.9, (completed + downloaded) / TOTAL_SIZE * 0.9))

                for name, size, expected_digest in PINNED_FILES:
                    destination = temporary / name
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    url = f"https://huggingface.co/{REPO_ID}/resolve/{REVISION}/{name}"
                    HttpDownloader(progress=progress).download(url, destination)
                    if destination.stat().st_size != size:
                        raise _VerificationError(f"檔案大小驗證失敗（{name}）")
                    digest = hashlib.sha256()
                    with destination.open("rb") as source:
                        for block in iter(lambda: source.read(4 * 1024 * 1024), b""):
                            digest.update(block)
                    if digest.hexdigest() != expected_digest:
                        raise _VerificationError(f"SHA-256 驗證失敗（{name}）")
                    completed += size
                    progress(0, TOTAL_SIZE)
                self._set("installing", 0.95)
                (temporary / ".complete.json").write_text(json.dumps({
                    "repo_id": REPO_ID, "revision": REVISION, "files": _manifest_files(),
                }), encoding="utf-8")
                os.rename(temporary, target)
            finally:
                _remove_scratch(temporary)
            self._set("idle", 1.0)
        except _VerificationError as exc:
            self._set("error", 0.0, str(exc))
        except Exception:
            logger.exception("Unable to install Japanese punctuation add-on")
            self._set("error", 0.0, "標點模型安裝失敗，請檢查網路與儲存空間後再試。")

    def remove(self):
        with self._lock:
            if self._state in BUSY:
                raise JaPunctAddonBusyError("標點模型正在安裝，請稍候再試。")
            target = install_directory()
            try:
                if target.exists():
                    scratch = target.with_name(f"{SCRATCH_PREFIX}removing-{uuid.uuid4().hex}")
                    os.rename(target, scratch)
                    _remove_scratch(scratch)
            except OSError as exc:
                message = "無法移除標點模型，請稍後再試。"
                self._set("error", 0.0, message)
                raise RuntimeError(message) from exc
            self._set("idle", 0.0)
            return self.status()


ja_punct_addon_installer = JaPunctAddonInstaller()
