import json
from unittest.mock import Mock

import pytest

from stream_translator_gpt import cpu_asr_benchmark as bench


@pytest.mark.parametrize("threads", [1, 2, 4])
def test_prediction_scales_reference_latency(threads):
    assert bench.predict(bench.REF_BENCH_MEDIAN_MS[threads] * 1.5, threads) == pytest.approx((
        bench.REF_2B_P95_MS[threads] * 1.5, bench.REF_NANO_P95_MS[threads] * 1.5))


def test_three_threads_interpolates(monkeypatch):
    monkeypatch.setattr(bench, "REF_BENCH_MEDIAN_MS", {2: 10, 4: 5})
    monkeypatch.setattr(bench, "REF_2B_P95_MS", {2: 900, 4: 500})
    monkeypatch.setattr(bench, "REF_NANO_P95_MS", {2: 400, 4: 300})
    assert bench.predict(10, 3) == (950, 500)


@pytest.mark.parametrize("step,runs", [(0.001, 40), (0.25, 3)])
def test_single_json_line(monkeypatch, capsys, step, runs):
    monkeypatch.setenv("SHERPA_ONNX_NUM_THREADS", "2")
    monkeypatch.setattr(bench, "memory", lambda: (200, None))
    session = Mock()
    clock = iter(i * step for i in range(100))
    bench.main(session, lambda: next(clock))
    assert session.run.call_count == 3 + runs
    inputs = session.run.call_args.args[1]
    assert inputs["A"].shape == (256, 1024) and inputs["A"].dtype == "uint8"
    assert inputs["B"].shape == (1024, 4096) and inputs["B"].dtype == "int8"
    line, = capsys.readouterr().out.splitlines()
    prefix, payload = line.split(" ", 1)
    assert prefix == "__ST_CPU_BENCHMARK__"
    large, nano = bench.predict(step * 1000, 2)
    assert json.loads(payload) == {
        "threads": 2, "logical_cores": bench.os.cpu_count() or 1,
        "bench_median_ms": pytest.approx(step * 1000),
        "predicted_2b_p95_ms": pytest.approx(large),
        "predicted_nano_p95_ms": pytest.approx(nano),
        "ram_total_bytes": 200, "ram_available_bytes": None,
    }


@pytest.mark.parametrize("cores,expected", [(16, 6), (6, 5), (4, 3), (2, 1), (1, 1)])
def test_auto_threads(monkeypatch, cores, expected):
    monkeypatch.delenv("SHERPA_ONNX_NUM_THREADS", raising=False)
    monkeypatch.setattr(bench, "_physical_cores", lambda: cores)
    assert bench._thread_count() == expected


@pytest.mark.parametrize("value,expected", [("12", 12), ("bad", 5), ("", 5), ("0", 5), ("-2", 5)])
def test_thread_override(monkeypatch, value, expected):
    monkeypatch.setenv("SHERPA_ONNX_NUM_THREADS", value)
    monkeypatch.setattr(bench, "_physical_cores", lambda: 6)
    assert bench._thread_count() == expected


@pytest.mark.parametrize("logical,expected", [(8, 3), (None, 1)])
def test_detection_failure(monkeypatch, logical, expected):
    monkeypatch.setattr(bench, "os", Mock(environ={}, cpu_count=lambda: logical))
    bench.os.name = "nt"
    monkeypatch.setattr(bench, "_windows_physical_cores", Mock(side_effect=OSError))
    assert bench._thread_count() == expected


@pytest.mark.parametrize("threads", [5, 6])
def test_prediction_uses_last_reference_row(threads):
    assert bench.predict(1, threads) == bench.predict(1, 4)


@pytest.mark.skipif(__import__("os").name != "nt", reason="Windows API")
def test_windows_physical_core_detection_runs_for_real():
    # Exercises the real GetLogicalProcessorInformationEx buffer walk, not a mock.
    cores = bench._windows_physical_cores()
    assert 1 <= cores <= (__import__("os").cpu_count() or 1)
