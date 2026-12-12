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
