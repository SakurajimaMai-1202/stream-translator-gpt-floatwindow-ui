"""Select opaque device IDs reported by the installed llama.cpp runtime."""
import logging
import os
import re
import subprocess
from threading import Lock
from functools import lru_cache
from pathlib import Path

from backend.core.external_process import run_external
from backend.core.hardware_detector import (
    detect_windows_dxgi_adapters, is_integrated_gpu_name, normalize_gpu_name,
)


logger = logging.getLogger(__name__)

# Third-party implicit Vulkan layers (game overlays, FPS/OC monitors) get
# loaded into every Vulkan process. On an RX 9070 XT they made llama.cpp's
# Vulkan backend crash with 0xC0000005 while loading the model; the same
# runtime and card pass with implicit layers disabled for the child process.
VULKAN_LAYER_ISOLATION = {"VK_LOADER_LAYERS_DISABLE": "~implicit~"}


def llama_child_env(base: dict | None = None) -> dict:
    """Environment for llama.cpp child processes; a user-set value wins."""
    env = dict(os.environ if base is None else base)
    for key, value in VULKAN_LAYER_ISOLATION.items():
        env.setdefault(key, value)
    return env


def parse_devices(output: str, adapters=None) -> list[dict]:
    adapters = adapters or []
    devices = []
    # llama.cpp: Vulkan0: AMD Radeon ... (8192 MiB, 7900 MiB free)
    pattern = re.compile(r"^\s*([\w.-]+):\s+(.+?)\s+\((\d+)\s*(?:MiB|MB),\s*(\d+)\s*(?:MiB|MB)\s+free\)", re.I)
    for line in output.splitlines():
        match = pattern.match(line)
        if not match:
            continue
        device_id, name, memory, free = match.groups()
        integrated = is_integrated_gpu_name(name)
        adapter = next((a for a in adapters if normalize_gpu_name(a.name) == normalize_gpu_name(name)), None)
        if adapter is not None:
            integrated = adapter.is_integrated
        devices.append(dict(id=device_id, name=name, memory_mb=int(memory),
                            free_memory_mb=int(free), is_integrated=integrated))
    return devices


def enumerate_devices(server_exe: str, allow_integrated_gpu: bool = False) -> dict:
    try:
        result = run_external([server_exe, "--list-devices"], capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=15, env=llama_child_env(),
                              creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        if result.returncode:
            raise ValueError((result.stderr or result.stdout or "Runtime 無法列出顯卡").strip()[-500:])
        adapters = detect_windows_dxgi_adapters() if os.name == "nt" else []
        devices = parse_devices((result.stdout or "") + "\n" + (result.stderr or ""), adapters)
        for device in devices:
            device["eligible"] = allow_integrated_gpu or not device["is_integrated"]
        return dict(devices=devices, error=None, server_exe=server_exe)
    except Exception as exc:
        logger.debug("列舉 llama.cpp 顯卡失敗", exc_info=True)
        return dict(devices=[], error=str(exc), server_exe=server_exe)


_runtime_help_lock = Lock()


def runtime_help(server_exe: str) -> str:
    try:
        stat = Path(server_exe).stat()
        # Serialize cold lookups so concurrent callers share the same subprocess.
        with _runtime_help_lock:
            return _runtime_help(server_exe, stat.st_mtime_ns, stat.st_size)
    except (OSError, subprocess.TimeoutExpired):
        logger.debug("讀取 llama.cpp 說明失敗", exc_info=True)
        return ""


def supports_device_selection(server_exe: str) -> bool:
    return "--device" in runtime_help(server_exe)


def gpu_logging_args(server_exe: str) -> list[str]:
    return ["--verbosity", "4"] if "--verbosity" in runtime_help(server_exe) else []


@lru_cache(maxsize=24)
def _runtime_help(server_exe: str, mtime_ns: int, size: int) -> str:
    result = run_external([server_exe, "--help"], capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=5, env=llama_child_env(),
                          creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    return (result.stdout or "") + "\n" + (result.stderr or "")


def select_device(devices: list[dict], requested: str = "auto", expected_name: str = "") -> dict:
    eligible = [d for d in devices if d.get("eligible", not d.get("is_integrated"))]
    if requested != "auto":
        selected = next((d for d in eligible if d["id"] == requested), None)
        if selected is None:
            raise ValueError("所選顯卡不可用或為已排除的內顯，請重新選擇顯卡。")
        if expected_name and normalize_gpu_name(selected["name"]) != normalize_gpu_name(expected_name):
            raise ValueError("所選顯卡的裝置編號已變更，請重新選擇顯卡。")
        return selected
    if not eligible:
        raise ValueError("此 Runtime 沒有可用的獨立顯卡。請選擇其他 Runtime、允許內顯，或將 GPU 層數設為 0 使用 CPU。")
    return max(eligible, key=lambda d: d.get("memory_mb", 0))


def update_gpu_evidence(selection: dict, line: str) -> None:
    if selection.get("mode") != "gpu":
        return
    selected = selection.get("selected_device") or {}
    name = normalize_gpu_name(selected.get("name"))
    device_id = selected.get("id", "")
    # Model placement is stronger evidence than backend initialization or a
    # list of all detected adapters. Require a placement/buffer log explicitly.
    identifies_device = (name and name in normalize_gpu_name(line)) or (
        device_id and re.search(r"(?<![\w])" + re.escape(device_id) + r"(?![\w])", line)
    )
    if identifies_device and re.search(r"using device|model buffer|buffer size", line, re.I):
        selection["evidence"] = line
    offload = re.search(r"offloaded\s+(\d+)(?:/\d+)?\s+layers", line, re.I)
    if offload:
        selection["offloaded_layers"] = int(offload.group(1))
    selection["confirmed"] = bool(selection.get("evidence") and (selection.get("offloaded_layers") or 0) > 0)
