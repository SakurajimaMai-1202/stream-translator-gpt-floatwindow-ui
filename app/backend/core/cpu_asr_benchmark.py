"""One CPU sidecar measurement per backend process, including failed attempts."""
import json
import math
import subprocess
import threading

from backend.config import settings
from backend.core.cpu_asr_runtime import resolve_profile_python
from backend.core.translator import _build_source_python_command

COHERE = "CohereLabs/cohere-transcribe-2.0"
NANO = COHERE + "-nano"
# Cohere 2B int8 peaked at 2.4 GB working set / 3.2 GB commit in the 2026-12-12 calibration.
RAM_NEED_2B_BYTES = int(3.5 * 1024**3)
PREFIX = "__ST_CPU_BENCHMARK__ "
_lock = threading.Lock()
_cached = None


def _unavailable(reason):
    return dict(available=False, reason=reason, recommended_model=COHERE, explanation=reason)


def _recommend(data):
    metrics = {}
    for key in ("threads", "logical_cores", "bench_median_ms", "predicted_2b_p95_ms",
                "predicted_nano_p95_ms", "ram_total_bytes", "ram_available_bytes"):
        value = data[key]
        if value is None and key.startswith("ram_"):
            metrics[key] = None
            continue
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError(key)
        metrics[key] = value
    ram = metrics["ram_available_bytes"]
    if ram is not None and ram < RAM_NEED_2B_BYTES:
        model, message = NANO, "可用記憶體較少，建議使用 Cohere Nano。"
    elif metrics["predicted_2b_p95_ms"] > 1000:
        model, message = NANO, "預估 Cohere 2B 辨識時間超過 1 秒，建議使用速度較快的 Cohere Nano。"
    else:
        model, message = COHERE, "預估辨識速度足夠，建議使用 Cohere 2B。"
    return dict(metrics, available=True, reason=None, recommended_model=model, explanation=message)


def _run(profile):
    try:
        python = resolve_profile_python(profile, "cpu")
        if not python:
            return _unavailable("尚未安裝 CPU 語音辨識執行環境。")
        cwd = str(settings.BASE_DIR.parent)
        command = _build_source_python_command(python, cwd)
        result = subprocess.run(
            [*command, "--cpu_asr_benchmark"], cwd=cwd, timeout=20, check=False,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode != 0:
            return _unavailable("電腦速度檢測失敗，仍可使用 Cohere 2B。")
        line, = (s for s in result.stdout.splitlines() if s.startswith(PREFIX))
        return _recommend(json.loads(line[len(PREFIX):]))
    except subprocess.TimeoutExpired:
        return _unavailable("電腦速度檢測逾時，仍可使用 Cohere 2B。")
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, OverflowError):
        return _unavailable("無法完成電腦速度檢測，仍可使用 Cohere 2B。")


def benchmark(profile, refresh=False):
    global _cached
    with _lock:
        if refresh or _cached is None:
            _cached = _run(profile)
        return _cached.copy()
