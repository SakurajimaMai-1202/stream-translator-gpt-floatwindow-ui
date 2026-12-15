"""Standalone CPU speed estimate. Keep audio, torch and ASR imports out of this path."""
import base64
import ctypes
import json
import os
import statistics
import time

BENCH_MODEL_B64 = "CAgSC2Zsb2F0d2luZG93Om4KGAoBQQoBQhIBWSINTWF0TXVsSW50ZWdlchINY3B1X2Fzcl9iZW5jaFoVCgFBEhAKDggCEgoKAxIBTQoDEgFLWhUKAUISEAoOCAMSCgoDEgFLCgMSAU5iFQoBWRIQCg4IBhIKCgMSAU0KAxIBTkIECgAQDQ=="

# Calibrated 2026-12-12 on the owner's PC (32 logical cores) with the CPU sidecar runtime
# (sherpa-onnx 2.0.4, onnxruntime 1.27): 120 Japanese stream segments cut by the app's VAD
# (6 s max), p95 of per-segment decode time. Bench values are the mean of the three runs at
# each thread count. ASR time does not scale linearly with threads, so keep one row per count.
REF_BENCH_MEDIAN_MS = {1: 2.458, 2: 1.246, 4: 0.690}
REF_2B_P95_MS = {1: 603, 2: 407, 4: 326}
REF_NANO_P95_MS = {1: 269, 2: 182, 4: 153}


def _parse_core_records(buffer, length):
    """Return each physical core's EfficiencyClass from RelationProcessorCore records.

    Each record starts with DWORD Relationship and DWORD Size, followed by
    PROCESSOR_RELATIONSHIP (BYTE Flags, BYTE EfficiencyClass, ...).
    """
    offset = 0
    classes = []
    while offset < length:
        size = ctypes.c_uint32.from_buffer(buffer, offset + 4).value
        if size < 10 or size > length - offset:
            return []
        classes.append(ctypes.c_uint8.from_buffer(buffer, offset + 9).value)
        offset += size
    return classes


def _windows_core_classes():
    query = ctypes.windll.kernel32.GetLogicalProcessorInformationEx
    query.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    relation_processor_core = 0
    length = ctypes.c_ulong()
    query(relation_processor_core, None, ctypes.byref(length))
    if not length.value:
        return []
    buffer = ctypes.create_string_buffer(length.value)
    if not query(relation_processor_core, buffer, ctypes.byref(length)):
        return []
    return _parse_core_records(buffer, length.value)


def _core_topology():
    """Return (physical cores, performance cores or None when all cores are alike)."""
    if os.name == "nt":
        try:
            classes = _windows_core_classes()
            if classes:
                fastest = max(classes)
                big = sum(1 for value in classes if value == fastest)
                return len(classes), (big if big < len(classes) else None)
        except (AttributeError, OSError, ValueError, ctypes.ArgumentError):
            pass
    return max(1, (os.cpu_count() or 2) // 2), None


def _thread_count():
    try:
        configured = int(os.environ.get("SHERPA_ONNX_NUM_THREADS", "0"))
    except ValueError:
        configured = 0
    if configured > 0:
        return configured
    # Short VAD segments stop scaling past ~6 threads (measured: 6 fastest, 12-16 slower).
    cores, big = _core_topology()
    if big is not None:
        # Hybrid CPU (e.g. Intel P + E cores): use the big cores; when there are fewer than
        # four, borrow small cores up to four (2 threads measured ~25% slower than 4).
        return max(1, min(6, max(big, min(4, cores - 1))))
    return max(1, min(6, cores - 1))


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
