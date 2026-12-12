"""Standalone CPU speed estimate. Keep audio, torch and ASR imports out of this path."""
import base64
import ctypes
import json
import os
import statistics
import time

BENCH_MODEL_B64 = "CAgSC2Zsb2F0d2luZG93Om4KGAoBQQoBQhIBWSINTWF0TXVsSW50ZWdlchINY3B1X2Fzcl9iZW5jaFoVCgFBEhAKDggCEgoKAxIBTQoDEgFLWhUKAUISEAoOCAMSCgoDEgFLCgMSAU5iFQoBWRIQCg4IBhIKCgMSAU0KAxIBTkIECgAQDQ=="

# Placeholders to be calibrated on the owner's PC, see calibration note.
REF_BENCH_MEDIAN_MS = {1: 32, 2: 16, 4: 8}
REF_2B_P95_MS = {1: 2400, 2: 1200, 4: 600}
REF_NANO_P95_MS = {1: 960, 2: 480, 4: 240}


def _thread_count():
    configured = os.environ.get("SHERPA_ONNX_NUM_THREADS", "").strip()
    if configured:
        return max(1, int(configured))
    return max(1, min(4, (os.cpu_count() or 2) // 2))


def predict(median_ms, threads):
    # Interpolate the per-ms ratios on six-core PCs. Clamp custom overrides.
    low = max(t for t in REF_BENCH_MEDIAN_MS if t <= threads)
    high = min((t for t in REF_BENCH_MEDIAN_MS if t >= threads), default=low)
    weight = (threads - low) / (high - low) if high != low else 0

    def estimate(table):
        a = table[low] / REF_BENCH_MEDIAN_MS[low]
        b = table[high] / REF_BENCH_MEDIAN_MS[high]
        return median_ms * (a + weight * (b - a))

    return estimate(REF_2B_P95_MS), estimate(REF_NANO_P95_MS)


def memory():
    if os.name == "nt":
        class MemoryStatus(ctypes.Structure):
            _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                        ("total", ctypes.c_uint64), ("available", ctypes.c_uint64),
                        ("remaining", ctypes.c_uint64 * 5)]

        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.total, status.available
        return None, None

    def read(key):
        try:
            size = os.sysconf(key) * os.sysconf("SC_PAGE_SIZE")
            return size if size > 0 else None
        except (AttributeError, ValueError, OSError):
            return None

    return read("SC_PHYS_PAGES"), read("SC_AVPHYS_PAGES")


def main(session=None, clock=time.perf_counter):
    import numpy as np

    threads = _thread_count()
    if session is None:
        import onnxruntime as ort

        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        session = ort.InferenceSession(base64.b64decode(BENCH_MODEL_B64), options,
                                       providers=["CPUExecutionProvider"])
    rng = np.random.default_rng(42)
    inputs = {"A": rng.integers(0, 256, (256, 1024), dtype=np.uint8),
              "B": rng.integers(-128, 128, (1024, 4096), dtype=np.int8)}
    for _ in range(3):
        session.run(None, inputs)
    samples = []
    deadline = clock() + 1.5
    for _ in range(40):
        start = clock()
        session.run(None, inputs)
        end = clock()
        samples.append((end - start) * 1000)
        if end >= deadline:
            break
    median = statistics.median(samples)
    large, nano = predict(median, threads)
    total, available = memory()
    print("__ST_CPU_BENCHMARK__", json.dumps({
        "threads": threads, "logical_cores": os.cpu_count() or 1,
        "bench_median_ms": median, "predicted_2b_p95_ms": large,
        "predicted_nano_p95_ms": nano, "ram_total_bytes": total,
        "ram_available_bytes": available,
    }, allow_nan=False))
