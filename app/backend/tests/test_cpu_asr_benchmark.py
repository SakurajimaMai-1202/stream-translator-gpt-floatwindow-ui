import asyncio
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.core import cpu_asr_benchmark as bench
from backend.core import translator
from backend.core.translator import TranslationContext


@pytest.fixture
def run(monkeypatch):
    monkeypatch.setattr(bench, "_cached", {})
    monkeypatch.setattr(bench, "_configured_threads", lambda: 0)
    monkeypatch.setattr(bench, "resolve_profile_python", lambda profile, backend: "cpu.exe" if backend == "cpu" else None)
    fake = Mock()
    monkeypatch.setattr(bench, "_run_external", fake)
    return fake


def test_speed_check_launches_through_run_external(monkeypatch):
    # A plain subprocess.run inherits the packaged DLL search path and onnxruntime fails to load.
    launch = Mock(return_value=subprocess.CompletedProcess(["py.exe"], 0, "out", ""))
    monkeypatch.setattr(bench, "run_external", launch)
    result = bench._run_external(["py.exe", "--cpu_asr_benchmark"], cwd="c", env={"A": "1"}, timeout=7)
    assert launch.call_args.args[0] == ["py.exe", "--cpu_asr_benchmark"]
    kwargs = launch.call_args.kwargs
    assert kwargs["env"] == {"A": "1"} and kwargs["cwd"] == "c" and kwargs["timeout"] == 7
    assert kwargs["capture_output"] is True
    assert result.returncode == 0 and result.stdout == "out"


@pytest.mark.parametrize("latency,ram,expected", [
    (1000, bench.RAM_NEED_2B_BYTES, bench.COHERE),
    (1001, None, bench.NANO), (999, None, bench.COHERE),
    (800, bench.RAM_NEED_2B_BYTES - 1, bench.NANO),
])
def test_cpu_recommendation_cache_and_refresh(run, latency, ram, expected):
    metrics = dict(threads=2, logical_cores=4, bench_median_ms=5,
                   predicted_2b_p95_ms=latency, predicted_nano_p95_ms=300,
                   ram_total_bytes=2**34, ram_available_bytes=ram)
    run.return_value = SimpleNamespace(returncode=0, stdout=bench.PREFIX + json.dumps(metrics))
    result = bench.benchmark("cuda")
    assert result["available"] and result["reason"] is None and result["explanation"]
    assert result["recommended_model"] == expected
    assert metrics.items() <= result.items()
    assert bench.benchmark("cuda") == result
    assert run.call_count == 1
    command = run.call_args.args[0]
    assert command[0] == "cpu.exe" and command[-1] == "--cpu_asr_benchmark"
    assert run.call_args.kwargs["timeout"] == 20
    bench.benchmark("cpu")
    assert bench.benchmark("cuda") == result and run.call_count == 2
    bench.benchmark("cuda", refresh=True)
    assert run.call_count == 3


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("cmd", 20), OSError("secret"),
                                   subprocess.CalledProcessError(1, "cmd"), None])
def test_failure_is_retried_and_safe(run, error):
    run.side_effect = error
    run.return_value = SimpleNamespace(returncode=0, stdout=bench.PREFIX + "{}")
    result = bench.benchmark("cuda")
    assert not result["available"] and result["recommended_model"] == bench.COHERE
    assert result["reason"] and "secret" not in result["reason"]
    assert bench.benchmark("cuda") == result and run.call_count == 2


def test_missing_sidecar(monkeypatch, run):
    monkeypatch.setattr(bench, "resolve_profile_python", lambda *_: None)
    assert not bench.benchmark("cuda")["available"]
    run.assert_not_called()


@pytest.mark.parametrize("model,backend,count,ms,send", [
    (bench.COHERE, "cpu", 10, 1001, True),
    (bench.COHERE, "auto", 10, 1001, True),
    ("oboroge0/Haas-ja-v1.0-onnx-quantized", "cpu", 10, 1500, True),
    (bench.COHERE, "gpu", 10, 1500, False),
    (bench.NANO, "cpu", 10, 1500, False),
    (bench.COHERE, "cpu", 9, 1500, False),
    (bench.COHERE, "cpu", 10, 1000, False),
])
def test_summary_slow_notice_once_per_task(model, backend, count, ms, send):
    context = TranslationContext(dict(asr_compute_backend=backend, use_nemo_asr=True,
                                      runtime_profile="cpu" if backend == "auto" else "cuda",
                                      nemo_asr_model=model), "task")
    events = []
    context._broadcast = events.append
    summary = context._summary
    now = summary.started
    summary.clock = lambda: now
    for _ in range(2):
        for i in range(count):
            summary.add({"asr_latency_ms": ms})
        now += 60
    summary.add({"asr_latency_ms": ms})
    summary.finish()
    expected = {"type": "status", "data": {"asr_slow": {
        "model": model, "p95_ms": ms, "suggested_model": bench.NANO}}}
    assert events == ([expected] if send else [])



def test_admin_endpoint_requires_local_token_and_refreshes(monkeypatch, run):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api import routes
    from backend.core import admin_auth

    app = FastAPI()
    routes.register_routes(app)
    monkeypatch.setattr(admin_auth, "get_admin_token", lambda: "startup")
    monkeypatch.setattr(routes, "get_config_manager", lambda: SimpleNamespace(
        get_config=lambda: {"runtime": {"profile": "cuda"}}))
    run.return_value = SimpleNamespace(returncode=0, stdout="invalid")
    path = "/api/asr/cpu-benchmark"
    headers = {admin_auth.TOKEN_HEADER: "startup"}
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        assert client.post(path).status_code == 403
        assert client.post(path, headers={**headers, "X-Forwarded-For": "10.0.0.1"}).status_code == 403
        run.assert_not_called()
        for suffix in ("", "", "?refresh=1"):
            response = client.post(path + suffix, headers=headers)
            assert response.status_code == 200 and not response.json()["available"]
        assert run.call_count == 3
        monkeypatch.setattr(admin_auth, "get_admin_token", lambda: None)
        assert client.post(path).status_code == 200
        assert client.post(path, headers={"X-Forwarded-For": "10.0.0.1"}).status_code == 403


@pytest.mark.parametrize("mismatch", ["請重新安裝 CPU ASR Runtime", None])
def test_frozen_sidecar_failure_is_safe(monkeypatch, run, mismatch):
    monkeypatch.setattr(bench.sys, "frozen", True, raising=False)
    monkeypatch.setattr(bench, "sidecar_engine_mismatch_message", lambda *_: mismatch)
    probe = Mock(side_effect=RuntimeError("secret"))
    monkeypatch.setattr(bench, "_validate_cpu_asr_runtime", probe)
    result = bench.benchmark("cuda")
    assert not result["available"] and "重新安裝" in result["reason"]
    assert "secret" not in result["reason"]
    assert probe.called == (mismatch is None)
    run.assert_not_called()


def test_benchmark_thread_override_invalidates_cache(monkeypatch, run):
    key = "SHERPA_ONNX_NUM_THREADS"
    monkeypatch.setenv(key, "2")
    metrics = dict(threads=2, logical_cores=8, bench_median_ms=5,
                   predicted_2b_p95_ms=900, predicted_nano_p95_ms=300,
                   ram_total_bytes=None, ram_available_bytes=None)
    run.return_value = SimpleNamespace(returncode=0, stdout=bench.PREFIX + json.dumps(metrics))
    bench.benchmark("cpu")
    assert run.call_args.kwargs["env"][key] == "2"
    monkeypatch.setattr(bench, "_configured_threads", lambda: 5)
    bench.benchmark("cpu")
    assert run.call_count == 2
    assert run.call_args.kwargs["env"][key] == "5"
    assert bench.os.environ[key] == "2"


@pytest.mark.parametrize("threads,inherited,expected", [(0, None, None), (0, "2", "2"), (6, "2", "6")])
def test_translator_thread_environment(monkeypatch, threads, inherited, expected):
    key = "SHERPA_ONNX_NUM_THREADS"
    env = {} if inherited is None else {key: inherited}
    monkeypatch.setattr(translator, "apply_model_cache_environment", env.copy)
    monkeypatch.setattr(translator, "persistent_process", None)
    monkeypatch.setattr("backend.core.reading_addon_installer.apply_reading_addon_environment", lambda _: None)
    monkeypatch.setattr("backend.core.ja_punct_addon_installer.apply_ja_punct_addon_environment", lambda _: None)
    monkeypatch.setattr("backend.core.ytdlp_addon.apply_ytdlp_addon_environment", lambda _: None)
    context = TranslationContext({"cpu_asr_threads": threads}, "threads")
    monkeypatch.setattr(context, "_build_command_args", lambda: ["python", "input"])
    launch = Mock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(translator, "popen_external", launch)
    context.running = True
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(context._process_loop())
    assert launch.call_args.kwargs["env"].get(key) == expected
