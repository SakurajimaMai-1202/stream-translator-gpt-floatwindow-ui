import os
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from fastapi import Request

from backend.api import llama
from backend.core import llama_devices
from backend.api import config as config_api


def test_model_profile_returns_matched_and_unmatched_responses():
    import asyncio

    matched = asyncio.run(llama.get_model_profile(r"C:\models\Hy-MT2-7B-IQ4_NL.gguf"))
    unmatched = asyncio.run(llama.get_model_profile("qwen2.5-7b-instruct-q4_k_m.gguf"))

    assert matched == {
        "matched": True,
        "id": "hy-mt2-7b",
        "name": "Hy-MT2 7B",
        "deployment_config": {
            "temp": 0.7, "top_p": 0.6, "top_k": 20, "repeat_penalty": 1.05,
            "n_ctx": 4096, "n_predict": 4096,
        },
    }
    assert unmatched == {"matched": False, "id": "", "name": "", "deployment_config": {}}


def test_failed_server_reports_missing_tensor_instead_of_exit_summary(monkeypatch, tmp_path):
    import asyncio
    import io
    import threading

    model = tmp_path / "Index-Translate-9B.gguf"
    runtime = tmp_path / "llama-server.exe"
    model.write_bytes(b"GGUF")
    runtime.write_bytes(b"runtime")
    root_cause = "llama_model_load: error loading model: missing tensor 'blk.32.ssm_conv1d.weight'"
    process = SimpleNamespace(
        pid=123,
        stdout=io.StringIO(""),
        stderr=io.StringIO("\n".join([
            root_cause,
            "llama_model_load_from_file_impl: failed to load model",
            f"common_init_from_params: failed to load model '{model}'",
            "main: exiting due to model loading error",
        ]) + "\n"),
        wait=lambda: 1,
    )
    pending = []
    original_thread = threading.Thread

    class DeferredThread:
        def __new__(cls, target, args=(), **kwargs):
            if target.__name__ not in {"log_output", "monitor_process"}:
                return original_thread(target=target, args=args, **kwargs)
            return super().__new__(cls)

        def __init__(self, target, args=(), **kwargs):
            self.target, self.args = target, args

        def start(self):
            pending.append(lambda: self.target(*self.args))

    monkeypatch.setattr(llama, "llama_state", llama.LlamaState())
    monkeypatch.setattr(llama, "popen_external", lambda *args, **kwargs: process)
    monkeypatch.setattr(llama, "_flash_attn_args", lambda *args: [])
    monkeypatch.setattr(threading, "Thread", DeferredThread)
    monkeypatch.setattr(llama, "configure_dedicated_file_logger", lambda *args: llama.logger)

    asyncio.run(llama.start_server(
        llama.ServerConfig(model_path=str(model), server_exe=str(runtime)),
        llama.BackgroundTasks(),
        Request({"type": "http", "client": ("127.0.0.1", 12345), "headers": []}),
    ))
    for run in pending:
        run()

    assert llama.llama_state.last_error == root_cause
    assert llama.llama_state.is_running is False
    assert llama.llama_state.server_process is None


def test_server_error_can_replace_generic_exit_with_delayed_root_cause():
    root_cause = "llama_model_load: error loading model: missing tensor 'blk.32.ssm_conv1d.weight'"
    assert llama._select_server_error("llama-server exited with code 1", root_cause) == root_cause
    assert llama._select_server_error(root_cause, "load_tensors: loading model tensors...") == root_cause


def test_relative_model_directory_is_resolved_from_portable_app_root(monkeypatch, tmp_path):
    app_root = tmp_path / "portable"
    model_dir = app_root / "models"
    model_dir.mkdir(parents=True)
    model_file = model_dir / "Hy-MT2.gguf"
    model_file.write_bytes(b"gguf")
    monkeypatch.setattr(llama, "get_app_root", lambda: app_root)

    import asyncio
    result = asyncio.run(llama.list_models("./models"))

    assert [model.name for model in result] == ["Hy-MT2.gguf"]
    assert result[0].path == str(model_file.absolute())


def test_configured_llama_runtime_has_priority_and_does_not_fallback(monkeypatch, tmp_path):
    configured = tmp_path / "custom" / "llama-server.exe"
    configured.parent.mkdir()
    configured.write_bytes(b"runtime")

    class ConfigManager:
        def get_config(self):
            return {"llama": {"server_exe": str(configured)}}

    monkeypatch.setattr(config_api, "get_config_manager", lambda: ConfigManager())
    assert llama._find_llama_server() == configured.resolve()

    configured.unlink()
    assert llama._find_llama_server() is None


def test_relative_custom_runtime_is_resolved_from_app_root(monkeypatch, tmp_path):
    monkeypatch.setattr(llama, "get_app_root", lambda: tmp_path)
    expected = tmp_path / "tools" / "llama-server.exe"
    assert llama._resolve_user_path("tools/llama-server.exe") == expected.resolve()


def test_custom_runtime_directory_resolves_to_server(monkeypatch, tmp_path):
    import asyncio

    runtime_dir = tmp_path / "custom"
    runtime_dir.mkdir()
    executable = runtime_dir / "llama-server.exe"
    executable.write_bytes(b"runtime")

    class ConfigManager:
        def get_config(self):
            return {"llama": {"server_exe": str(runtime_dir)}}

    monkeypatch.setattr(config_api, "get_config_manager", lambda: ConfigManager())
    version = "version: 0.7.0-dev (build 11669, commit 620d2225c)"
    run = Mock(return_value=SimpleNamespace(
        returncode=0,
        stdout="",
        stderr=(
            "ggml_vulkan: Found 1 Vulkan devices:\n"
            f"{version}\n"
            "built with Clang 20.1.8 for Windows x86_64\n"
        ),
    ))
    env = {"TEST_LLAMA_ENV": "1"}
    monkeypatch.setattr(llama, "run_external", run)
    monkeypatch.setattr(llama, "llama_child_env", lambda: env)
    monkeypatch.setattr(llama, "_runtime_info_cache", {})
    monkeypatch.setattr(llama, "_runtime_info_cache_at", 0.0)
    monkeypatch.setattr(llama, "_runtime_info_cache_key", "")
    assert llama._find_llama_server() == executable.resolve()
    result = asyncio.run(llama.validate_runtime_path(
        llama.RuntimePathRequest(server_exe=str(runtime_dir)),
        Request({"type": "http", "client": ("127.0.0.1", 12345), "headers": []}),
    ))
    assert result["path"] == str(executable.resolve())
    assert result["version"] == version
    assert llama._get_llama_runtime_info()["version"] == version
    expected_call = call(
        [str(executable.resolve()), "--version"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=5, env=env,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    assert run.call_args_list == [expected_call, expected_call]


def test_custom_runtime_directory_without_server_does_not_fallback(monkeypatch, tmp_path):
    import asyncio
    import pytest

    runtime_dir = tmp_path / "empty"
    runtime_dir.mkdir()

    class ConfigManager:
        def get_config(self):
            return {"llama": {"server_exe": str(runtime_dir)}}

    monkeypatch.setattr(config_api, "get_config_manager", lambda: ConfigManager())
    assert llama._find_llama_server() is None
    with pytest.raises(llama.HTTPException, match="llama-server.exe"):
        asyncio.run(llama.validate_runtime_path(
            llama.RuntimePathRequest(server_exe=str(runtime_dir)),
            Request({"type": "http", "client": ("127.0.0.1", 12345), "headers": []}),
        ))


def test_validate_model_path_checks_gguf_header(tmp_path):
    import asyncio
    model = tmp_path / "translation.gguf"
    model.write_bytes(b"GGUF" + b"\0" * 16)
    result = asyncio.run(llama.validate_model_path(llama.ModelPathRequest(model_path=str(model))))
    assert result["path"] == str(model.resolve())


def test_validate_model_path_rejects_renamed_file(tmp_path):
    import asyncio
    import pytest
    model = tmp_path / "translation.gguf"
    model.write_bytes(b"ZIP!")
    with pytest.raises(llama.HTTPException, match="GGUF"):
        asyncio.run(llama.validate_model_path(llama.ModelPathRequest(model_path=str(model))))


_NVIDIA_SMI_GPU = "NVIDIA GeForce RTX 4060 Ti, 3055, 16380, 32"


@pytest.mark.parametrize(
    "stdout, expected_used",
    [
        (_NVIDIA_SMI_GPU + "\n", 3055.0),
        ("NVIDIA GeForce RTX 4060 Ti, [N/A], 16380, 32\n", None),
        (_NVIDIA_SMI_GPU + "\nSecond GPU, 100, 1000, 25\n", 3055.0),
    ],
)
def test_resource_status_parses_first_gpu_and_reuses_cache(monkeypatch, stdout, expected_used):
    run = Mock(return_value=SimpleNamespace(returncode=0, stdout=stdout, stderr=""))
    monkeypatch.setattr(llama.subprocess, "run", run)
    monkeypatch.setattr(llama, "_resource_status_cache", {})
    monkeypatch.setattr(llama, "_resource_status_cache_at", 0.0)

    first = llama._collect_resource_status()
    second = llama._collect_resource_status()

    run.assert_called_once_with(
        [
            "nvidia-smi",
            "--query-gpu=name,memory.used,memory.total,utilization.gpu",
            "--format=csv,noheader,nounits",
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=3, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    assert first == second
    if expected_used is None:
        assert "vram_used_mb" not in first
    else:
        assert first["vram_used_mb"] == expected_used
    assert first["gpu_name"] == "NVIDIA GeForce RTX 4060 Ti"
    assert first["vram_total_mb"] == 16380.0
    assert first["gpu_percent"] == 32.0


def test_flash_attention_uses_explicit_value_for_new_runtime(monkeypatch, tmp_path):
    (tmp_path / "new-llama-server.exe").touch()
    monkeypatch.setattr(
        llama_devices,
        "run_external",
        lambda *args, **kwargs: SimpleNamespace(
            stdout="--flash-attn [on|off|auto] set Flash Attention use",
            stderr="",
        ),
    )

    assert llama._flash_attn_args(str(tmp_path / "new-llama-server.exe"), "auto") == ["--flash-attn", "auto"]


def test_flash_attention_uses_boolean_switch_for_old_runtime(monkeypatch, tmp_path):
    (tmp_path / "old-llama-server.exe").touch()
    monkeypatch.setattr(
        llama_devices,
        "run_external",
        lambda *args, **kwargs: SimpleNamespace(
            stdout="--flash-attn enable Flash Attention",
            stderr="",
        ),
    )

    assert llama._flash_attn_args(str(tmp_path / "old-llama-server.exe"), "on") == ["--flash-attn"]
    assert llama._flash_attn_args(str(tmp_path / "old-llama-server.exe"), "auto") == []


def test_no_mmap_uses_load_mode_none_for_new_runtime(monkeypatch, tmp_path):
    (tmp_path / "new-llama-server.exe").touch()
    monkeypatch.setattr(
        llama_devices,
        "run_external",
        lambda *args, **kwargs: SimpleNamespace(
            stdout="--load-mode MODE model loading mode",
            stderr="",
        ),
    )

    assert llama._no_mmap_args(str(tmp_path / "new-llama-server.exe")) == ["--load-mode", "none"]


def test_no_mmap_uses_legacy_switch_for_old_runtime(monkeypatch, tmp_path):
    (tmp_path / "old-llama-server.exe").touch()
    monkeypatch.setattr(
        llama_devices,
        "run_external",
        lambda *args, **kwargs: SimpleNamespace(
            stdout="--mmap, --no-mmap whether to memory-map model",
            stderr="",
        ),
    )

    assert llama._no_mmap_args(str(tmp_path / "old-llama-server.exe")) == ["--no-mmap"]


def test_index_translate_disables_thinking_with_reasoning_off(monkeypatch, tmp_path):
    (tmp_path / "newest-llama-server.exe").touch()
    monkeypatch.setattr(
        llama_devices,
        "run_external",
        lambda *args, **kwargs: SimpleNamespace(
            stdout="-rea,  --reasoning [on|off|auto]        Use reasoning/thinking in the chat\n"
                   "--chat-template-kwargs STRING sets additional params",
            stderr="",
        ),
    )

    assert llama._disable_thinking_args(str(tmp_path / "newest-llama-server.exe")) == ["--reasoning", "off"]


def test_index_translate_disables_thinking_with_chat_template_kwargs(monkeypatch, tmp_path):
    (tmp_path / "new-llama-server.exe").touch()
    monkeypatch.setattr(
        llama_devices,
        "run_external",
        lambda *args, **kwargs: SimpleNamespace(
            stdout="--chat-template-kwargs STRING sets additional params\n--reasoning-budget N token budget",
            stderr="",
        ),
    )

    assert llama._disable_thinking_args(str(tmp_path / "new-llama-server.exe")) == [
        "--chat-template-kwargs", '{"enable_thinking": false}',
    ]


def test_index_translate_falls_back_to_reasoning_budget_or_nothing(monkeypatch, tmp_path):
    (tmp_path / "mid-llama-server.exe").touch()
    (tmp_path / "old-llama-server.exe").touch()
    monkeypatch.setattr(
        llama_devices,
        "run_external",
        lambda *args, **kwargs: SimpleNamespace(stdout="--reasoning-budget N token budget", stderr=""),
    )
    assert llama._disable_thinking_args(str(tmp_path / "mid-llama-server.exe")) == ["--reasoning-budget", "0"]

    monkeypatch.setattr(
        llama_devices,
        "run_external",
        lambda *args, **kwargs: SimpleNamespace(stdout="-m FNAME model path", stderr=""),
    )
    assert llama._disable_thinking_args(str(tmp_path / "old-llama-server.exe")) == []


def test_index_translate_model_detection():
    assert llama._is_index_translate_model("Index-Translate-9B.i1-IQ4_XS.gguf") is True
    assert llama._is_index_translate_model(r"D:\models\Index-Translate-2B.Q4_K_M.gguf") is True
    assert llama._is_index_translate_model("index_translate-2b.gguf") is True
    assert llama._is_index_translate_model("Hy-MT2-7B-UD-Q4_K_XL.gguf") is False
    assert llama._is_index_translate_model("gemma-4-e2b.gguf") is False


def test_hymt_models_force_flash_attention_and_mmap_off():
    assert llama._is_hymt_model("Hy-MT2-7B.i1-Q6_K.gguf") is True
    assert llama._is_hymt_model("Hy-MT2-7B-UD-Q4_K_XL.gguf") is True
    assert llama._is_hymt_model("Hy-MT1.5-7B.gguf") is True
    for filename in ("Hy-MT3-7B-Q4_K_M.gguf", "HY_MT3-1.8B-Q8_0.gguf"):
        assert llama._is_hymt_model(filename) is False
        for options in (("on", False), ("off", True)):
            assert llama._effective_memory_options(filename, *options) == options
    assert llama._is_hymt_model("hy_mt-translation.gguf") is True
    assert llama._effective_memory_options("Hy-MT2-7B.gguf", "auto", False) == ("off", True)


def test_other_models_keep_requested_memory_options():
    assert llama._is_hymt_model("gemma-4-e2b.gguf") is False
    assert llama._effective_memory_options("gemma-4-e2b.gguf", "auto", False) == ("auto", False)


def test_translation_uses_saved_model_sampling_parameters(monkeypatch):
    captured = {}

    class ConfigManager:
        def get_config(self):
            return {"llama": {"temp": 0.7, "top_p": 0.6, "top_k": 20, "repeat_penalty": 1.05, "n_predict": 768}}

    async def fake_inference(request):
        captured.update(request.model_dump())
        return {"text": "譯文", "model": "HY-MT"}

    monkeypatch.setattr(config_api, "get_config_manager", lambda: ConfigManager())
    monkeypatch.setattr(llama, "inference", fake_inference)
    monkeypatch.setattr(llama.llama_state, "is_running", True)

    import asyncio
    result = asyncio.run(llama.translate_with_llama(llama.TranslateRequest(text="hello")))

    assert result["translated"] == "譯文"
    assert captured["temperature"] == 0.7
    assert captured["top_p"] == 0.6
    assert captured["top_k"] == 20
    assert captured["repeat_penalty"] == 1.05
    assert captured["max_tokens"] == 768


def _fake_server_launch(monkeypatch, tmp_path):
    import asyncio
    import io
    import threading

    model = tmp_path / "model.gguf"
    runtime = tmp_path / "llama-server.exe"
    model.write_bytes(b"GGUF")
    runtime.write_bytes(b"runtime")
    processes = []
    pending = []
    original_thread = threading.Thread

    class DeferredThread:
        def __new__(cls, target, args=(), **kwargs):
            if target.__name__ not in {"log_output", "monitor_process"}:
                return original_thread(target=target, args=args, **kwargs)
            return super().__new__(cls)

        def __init__(self, target, args=(), **kwargs):
            self.target, self.args = target, args

        def start(self):
            pending.append(self.target.__name__)

    def fake_popen(*args, **kwargs):
        events = []
        process = SimpleNamespace(
            pid=123 + len(processes), stdout=io.StringIO(""), stderr=io.StringIO(""),
            kill=lambda: events.append("kill"),
            wait=lambda timeout=None: events.append(("wait", timeout)) or 0,
            events=events,
        )
        processes.append(process)
        return process

    monkeypatch.setattr(llama, "llama_state", llama.LlamaState())
    monkeypatch.setattr(llama, "_server_start_lock", asyncio.Lock())
    monkeypatch.setattr(llama, "_find_llama_server", lambda: runtime)
    monkeypatch.setattr(llama, "popen_external", fake_popen)
    monkeypatch.setattr(llama, "supports_device_selection", lambda *args: False)
    monkeypatch.setattr(llama, "_flash_attn_args", lambda *args: [])
    monkeypatch.setattr(llama, "configure_dedicated_file_logger", lambda *args: llama.logger)
    monkeypatch.setattr(threading, "Thread", DeferredThread)
    config = llama.ServerConfig(model_path=str(model))
    request = Request({"type": "http", "client": ("127.0.0.1", 12345), "headers": []})
    return config, request, processes, DeferredThread


def test_concurrent_server_starts_spawn_once_and_stop_rejects_starting(monkeypatch, tmp_path):
    import asyncio
    import pytest

    config, request, processes, _ = _fake_server_launch(monkeypatch, tmp_path)
    original_to_thread = asyncio.to_thread

    async def scenario():
        resolving = asyncio.Event()
        release = asyncio.Event()

        async def slow_to_thread(func, *args, **kwargs):
            if func is llama.supports_device_selection:
                resolving.set()
                await release.wait()
                return False
            return await original_to_thread(func, *args, **kwargs)

        monkeypatch.setattr(asyncio, "to_thread", slow_to_thread)

        async def second_start():
            await resolving.wait()
            try:
                with pytest.raises(llama.HTTPException) as stopped:
                    await llama.stop_server()
                assert stopped.value.status_code == 409
                assert stopped.value.detail == "伺服器正在啟動或停止中，請稍後再試"
                assert processes == []
                return await llama.start_server(config, llama.BackgroundTasks(), request)
            finally:
                release.set()

        results = await asyncio.gather(
            llama.start_server(config, llama.BackgroundTasks(), request),
            second_start(), return_exceptions=True,
        )
        assert results[0]["status"] == "started"
        assert isinstance(results[1], llama.HTTPException)
        assert results[1].status_code == 409
        assert results[1].detail == "伺服器正在啟動或停止中，請稍後再試"
        assert len(processes) == 1
        assert llama.llama_state.server_process is processes[0]
        assert not llama._server_start_lock.locked()
        with pytest.raises(llama.HTTPException) as running:
            await llama.start_server(config, llama.BackgroundTasks(), request)
        assert "執行中" in running.value.detail
        assert len(processes) == 1

    asyncio.run(scenario())


def test_failed_start_kills_waits_and_allows_retry(monkeypatch, tmp_path):
    import asyncio
    import pytest
    import threading

    waits = []

    config, request, processes, thread = _fake_server_launch(monkeypatch, tmp_path)
    original_start = thread.start

    def fail_monitor(self):
        if self.target.__name__ == "monitor_process":
            wait = processes[0].wait

            def record_wait(timeout):
                waits.append(threading.get_ident())
                return wait(timeout)

            processes[0].wait = record_wait
            raise RuntimeError("monitor thread failed")
        original_start(self)

    monkeypatch.setattr(thread, "start", fail_monitor)

    async def scenario():
        with pytest.raises(llama.HTTPException) as failed:
            await llama.start_server(config, llama.BackgroundTasks(), request)
        assert failed.value.status_code == 500
        assert len(waits) == 1 and waits[0] != threading.get_ident()
        assert processes[0].events == ["kill", ("wait", 5)]
        assert llama.llama_state.server_process is None
        assert not llama.llama_state.is_running
        assert not llama.llama_state.is_ready
        assert not llama._server_start_lock.locked()
        monkeypatch.setattr(thread, "start", original_start)
        result = await llama.start_server(config, llama.BackgroundTasks(), request)
        assert result["status"] == "started"
        assert len(processes) == 2
        assert llama.llama_state.server_process is processes[1]

    asyncio.run(scenario())


def test_start_validation_error_releases_lock(monkeypatch, tmp_path):
    import asyncio
    import pytest

    config, request, processes, _ = _fake_server_launch(monkeypatch, tmp_path)

    async def scenario():
        with pytest.raises(llama.HTTPException) as failed:
            await llama.start_server(llama.ServerConfig(), llama.BackgroundTasks(), request)
        assert failed.value.status_code == 400
        assert not llama._server_start_lock.locked()
        assert processes == []
        assert (await llama.start_server(config, llama.BackgroundTasks(), request))["status"] == "started"

    asyncio.run(scenario())


def test_failed_start_does_not_clear_newer_process_state(monkeypatch, tmp_path):
    import asyncio
    import pytest

    config, request, processes, thread = _fake_server_launch(monkeypatch, tmp_path)
    newer = object()

    def fail_monitor(self):
        if self.target.__name__ == "monitor_process":
            llama.llama_state.server_process = newer
            llama.llama_state.is_ready = True
            raise RuntimeError("monitor thread failed")

    monkeypatch.setattr(thread, "start", fail_monitor)
    with pytest.raises(llama.HTTPException):
        asyncio.run(llama.start_server(config, llama.BackgroundTasks(), request))
    assert processes[0].events == ["kill", ("wait", 5)]
    assert llama.llama_state.server_process is newer
    assert llama.llama_state.is_running
    assert llama.llama_state.is_ready
    assert not llama._server_start_lock.locked()


def test_stop_waits_off_event_loop_and_kills_on_timeout(monkeypatch):
    import asyncio
    import threading

    state = llama.LlamaState()
    state.is_running = state.is_ready = True
    events = []
    wait_threads = []

    def wait(timeout):
        events.append(("wait", timeout))
        wait_threads.append(threading.get_ident())
        if len(wait_threads) == 1:
            raise subprocess.TimeoutExpired("llama-server", timeout)
        return 0

    state.server_process = SimpleNamespace(
        terminate=lambda: events.append("terminate"),
        kill=lambda: events.append("kill"),
        wait=wait,
    )
    monkeypatch.setattr(llama, "llama_state", state)
    monkeypatch.setattr(llama, "_server_start_lock", asyncio.Lock())

    assert asyncio.run(llama.stop_server()) == {"status": "stopped"}
    assert events == ["terminate", ("wait", 5), "kill", ("wait", 5)]
    assert all(thread_id != threading.get_ident() for thread_id in wait_threads)
    assert state.server_process is None
    assert not state.is_running and not state.is_ready


def test_stop_adopted_external_server_preserves_state(monkeypatch):
    import asyncio
    import pytest

    state = llama.LlamaState()
    state.is_running = True
    state.is_ready = True
    state.server_url = "http://127.0.0.1:8081"
    state.current_model = "external.gguf"
    state.gpu_selection = {"mode": "external"}
    before = vars(state).copy()
    monkeypatch.setattr(llama, "llama_state", state)
    monkeypatch.setattr(llama, "_server_start_lock", asyncio.Lock())

    with pytest.raises(llama.HTTPException) as stopped:
        asyncio.run(llama.stop_server())
    assert stopped.value.status_code == 409
    assert "並非由本應用程式啟動" in stopped.value.detail
    assert "手動關閉" in stopped.value.detail
    assert vars(state) == before


def test_probe_route_adopts_a_server_started_after_launch(monkeypatch):
    import asyncio

    calls = []

    async def fake_probe():
        calls.append("probe")
        return True

    async def fake_status():
        return {"is_running": True, "is_ready": True}

    monkeypatch.setattr(llama, "probe_existing_llama_server", fake_probe)
    monkeypatch.setattr(llama, "get_server_status", fake_status)

    assert asyncio.run(llama.probe_server()) == {"is_running": True, "is_ready": True}
    assert calls == ["probe"]
