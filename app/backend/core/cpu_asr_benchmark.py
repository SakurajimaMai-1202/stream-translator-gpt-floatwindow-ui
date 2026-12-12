"""Cache successful CPU measurements per runtime profile."""
import json
import math
import subprocess
import sys
import threading
import time

from backend.config import settings
from backend.core.cpu_asr_runtime import resolve_profile_python, sidecar_engine_mismatch_message
from backend.core.translator import _build_source_python_command, _validate_cpu_asr_runtime

COHERE = "CohereLabs/cohere-transcribe-2.0"
NANO = COHERE + "-nano"
# Cohere 2B int8 peaked at 2.4 GB working set / 3.2 GB commit in the 2026-12-12 calibration.
RAM_NEED_2B_BYTES = int(3.5 * 1024**3)
PREFIX = "__ST_CPU_BENCHMARK__ "
_lock = threading.Lock()
_cached = {}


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
        timeout = 20
        if getattr(sys, "frozen", False):
            mismatch = sidecar_engine_mismatch_message(profile, "cpu")
            if mismatch:
                return _unavailable(mismatch)
            started = time.monotonic()
            try:
                _validate_cpu_asr_runtime(python, timeout=timeout)
            except RuntimeError:
                return _unavailable("CPU ASR sidecar 無法啟動；請在 ASR 模型管理重新安裝與目前版本相符的 sherpa-onnx CPU sidecar。")
            timeout = max(0, timeout - (time.monotonic() - started))
        cwd = str(settings.BASE_DIR.parent)
        command = _build_source_python_command(python, cwd)
        result = subprocess.run(
            [*command, "--cpu_asr_benchmark"], cwd=cwd, timeout=timeout, check=False,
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
    with _lock:
        if refresh:
            _cached.pop(profile, None)
        if profile in _cached:
            return _cached[profile].copy()
        result = _run(profile)
        if result["available"]:
            _cached[profile] = result.copy()
        return result
