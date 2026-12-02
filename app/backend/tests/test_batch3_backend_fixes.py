import ast
import asyncio
import threading
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest


APP = Path(__file__).resolve().parents[2]


def test_webview_host_has_no_corrupted_strings():
    tree = ast.parse((APP / "webview2_host.py").read_text(encoding="utf-8"))
    assert not [
        node.lineno for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and "??" in node.value
    ]


def test_download_manager_has_one_directory_size():
    path = APP / "backend/core/model_download_manager.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    manager = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                   and node.name == "ModelDownloadManager")
    assert sum(isinstance(node, ast.FunctionDef) and node.name == "_directory_size"
               for node in manager.body) == 1


@pytest.mark.parametrize("via_start", [True, False], ids=["startup-cancel", "post-probe-guard"])
def test_stop_during_command_probe(monkeypatch, via_start):
    from backend.core import translator

    async def exercise():
        context = translator.TranslationContext({}, "batch3")
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        loop_thread = threading.get_ident()

        def probe():
            assert threading.get_ident() != loop_thread
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return ["unused"]

        offload = AsyncMock(wraps=asyncio.to_thread)
        after_probe = Mock(side_effect=AssertionError("startup continued after stop"))
        monkeypatch.setattr(asyncio, "to_thread", offload)
        monkeypatch.setattr(context, "_build_command_args", probe)
        monkeypatch.setattr(translator, "_collect_command_secrets", after_probe)
        if via_start:
            await context.start()
            startup = context._startup_task
        else:
            # Let the probe return normally to exercise the guard independently of cancellation.
            context.running = True
            startup = asyncio.create_task(context._process_loop())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await asyncio.wait_for(context.stop(), 2)
        finally:
            release.set()
        if via_start:
            assert startup.cancelled()
        else:
            await startup
        offload.assert_any_await(probe)
        after_probe.assert_not_called()
        assert context.stop_requested and not context.running
        assert context.process is None

    asyncio.run(exercise())
