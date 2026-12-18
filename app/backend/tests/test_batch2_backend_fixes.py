import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("source,keep", [("file", False), ("url", False), ("system_audio", False)])
def test_local_asr_lifetime(tmp_path, source, keep):
    from backend.core.config_manager import ConfigManager

    manager = ConfigManager(tmp_path / "config.yaml")
    config = manager.get_config()
    config["input"]["audio_source"] = source
    args = manager.to_main_args(config)
    assert args["preload_asr_model"] is True
    assert args["keep_asr_loaded"] is keep


@pytest.mark.parametrize("running,error", [(True, ""), (False, "Port 8765 is occupied")])
def test_server_info(monkeypatch, running, error):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api import routes

    manager = SimpleNamespace(get_config=lambda: {"server": {"enable_subtitle_sharing": "false"}})
    monkeypatch.setattr(routes, "get_config_manager", lambda: manager)
    monkeypatch.setattr(routes, "get_tailscale_info",
                        lambda: {"installed": False, "running": False, "dns_name": "", "ips": []})
    app = FastAPI()
    routes.register_routes(app)
    app.state.public_server_status = {"running": running, "error": error, "port": 8765}
    with TestClient(app) as client:
        response = client.get("/api/server/info")
    assert response.status_code == 200
    info = response.json()
    assert info["enable_subtitle_sharing"] is False
    assert info["public_server_running"] is running
    assert info["public_server_error"] == error


def test_cross_loop_bounded_broadcast():
    from backend.core.translator import TranslationContext

    context = TranslationContext({}, "test")
    ready = {"type": "status", "data": {"asr_ready": True}}
    final = {"type": "status", "data": {"status": "completed"}}

    async def observe():
        loop = asyncio.get_running_loop()
        errors = []
        loop.set_exception_handler(lambda loop, details: errors.append(details))
        queue = context._subscribe()

        async def produce():
            context._loop = asyncio.get_running_loop()
            context._broadcast({"type": "ping", "data": {}})
            assert gate.wait(5)
            context._broadcast(ready)
            for number in range(queue.maxsize):
                context._broadcast({"type": "subtitle", "data": {"number": number}})
            context._broadcast(final)

        try:
            with ThreadPoolExecutor(1) as worker:
                first = asyncio.create_task(queue.get())
                await asyncio.sleep(0)
                # Consume the wake-up separately from the overflow burst.
                gate = threading.Event()
                done = asyncio.wrap_future(worker.submit(asyncio.run, produce()))
                try:
                    assert (await asyncio.wait_for(first, 3))["type"] == "ping"
                finally:
                    gate.set()
                await done
                await asyncio.sleep(0)
            assert queue.qsize() == queue.maxsize == 256
            assert queue.get_nowait() == ready
            assert [queue.get_nowait()["data"]["number"] for _ in range(254)] == list(range(2, 256))
            assert queue.get_nowait() == final
            assert not errors
        finally:
            context._unsubscribe(queue)

    asyncio.run(observe(), debug=True)
