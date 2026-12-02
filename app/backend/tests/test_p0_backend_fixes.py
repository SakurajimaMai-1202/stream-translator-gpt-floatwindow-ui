import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.core import translator


def test_stop_during_addon_setup_prevents_launch(monkeypatch):
    release = threading.Event()
    spawn = Mock()
    monkeypatch.setattr(translator, "persistent_process", None)
    monkeypatch.setattr(translator, "popen_external", spawn)
    monkeypatch.setattr(translator, "apply_model_cache_environment", dict)
    monkeypatch.setattr("backend.core.reading_addon_installer.apply_reading_addon_environment", lambda env: None)
    context = translator.TranslationContext({}, "stop-during-setup")
    monkeypatch.setattr(context, "_build_command", lambda: ["engine", "loopback"])

    async def exercise():
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()

        def pause(env):
            loop.call_soon_threadsafe(entered.set)
            release.wait(5)

        monkeypatch.setattr("backend.core.ytdlp_addon.apply_ytdlp_addon_environment", pause)
        await context.start()
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            await context.stop()
            assert context._startup_task.done()
        finally:
            release.set()

    asyncio.run(exercise())
    spawn.assert_not_called()


def test_cli_preserves_explicit_zeroes(monkeypatch):
    values = {
        "device_index": 0,
        "prefix_retention_length": 0.0,
        "omnivad_pad_start_frame": 0,
        "qwen3_rms_threshold": 0.0,
    }
    monkeypatch.setattr(translator, "_resolve_profile_python", lambda *args: None)
    monkeypatch.setattr(translator, "_get_supported_cli_args", lambda *args: frozenset(values))
    command = translator.TranslationContext(values, "zeroes")._build_command()
    for key, value in values.items():
        assert command[command.index(f"--{key}") + 1] == str(value)


@pytest.mark.parametrize(("server", "enabled"), [
    ({}, True),
    ({"enable_subtitle_sharing": True}, True),
    *[({"enable_subtitle_sharing": value}, False) for value in ("false", "0", None, 0, 1, False)],
])
def test_sharing_requires_boolean_true(monkeypatch, server, enabled):
    from backend import public_app

    manager = SimpleNamespace(get_config=lambda: {"server": server})
    monkeypatch.setattr(public_app, "get_config_manager", lambda: manager)
    assert public_app._is_subtitle_sharing_enabled() is enabled


def test_public_status_hides_pid(monkeypatch):
    from backend import public_app

    display = {"status": "running", "stage": "capture", "message": "Ready", "asr_ready": True}
    data = {**display, "pid": 1234}

    async def events():
        yield {"type": "status", "data": data}

    async def read_stream():
        response = await public_app.public_stream_subtitles("task")
        return "".join([chunk async for chunk in response.body_iterator])

    monkeypatch.setattr(public_app, "_is_subtitle_sharing_enabled", lambda: True)
    monkeypatch.setattr(public_app, "get_task", lambda _: SimpleNamespace(stream_output=events))
    header, payload = asyncio.run(read_stream()).strip().splitlines()
    assert header == "event: status"
    assert json.loads(payload.removeprefix("data: ")) == display
    assert data["pid"] == 1234
