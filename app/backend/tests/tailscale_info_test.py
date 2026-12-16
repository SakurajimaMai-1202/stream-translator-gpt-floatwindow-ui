import json
import os
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from backend.core import tailscale_info


EXE = str(Path(__file__).resolve().with_name("fake-tailscale.EXE"))
EMPTY_INFO = {"installed": True, "running": False, "dns_name": "", "ips": []}


@pytest.fixture
def run_cli(monkeypatch):
    tailscale_info._reset_cache()
    monkeypatch.delenv("ProgramFiles", raising=False)
    monkeypatch.setattr(tailscale_info.shutil, "which", lambda name: EXE)
    run = Mock()
    monkeypatch.setattr(tailscale_info.subprocess, "run", run)
    yield run
    tailscale_info._reset_cache()


def status_result(state, **fields):
    stdout = json.dumps({"BackendState": state, **fields}).encode("utf-8")
    return subprocess.CompletedProcess([EXE], 0, stdout=stdout)


def test_cli_not_found(monkeypatch, run_cli):
    monkeypatch.setattr(tailscale_info.shutil, "which", lambda name: None)
    assert tailscale_info.get_tailscale_info() == {**EMPTY_INFO, "installed": False}
    run_cli.assert_not_called()


@pytest.mark.skipif(os.name != "nt", reason="Windows executable lookup")
def test_program_files_exe_is_preferred(monkeypatch, tmp_path, run_cli):
    exe = tmp_path / "Tailscale" / "tailscale.exe"
    exe.parent.mkdir()
    exe.touch()
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    which = Mock(return_value=EXE)
    monkeypatch.setattr(tailscale_info.shutil, "which", which)
    run_cli.return_value = status_result("Running")

    assert tailscale_info.get_tailscale_info()["running"] is True
    which.assert_not_called()
    assert run_cli.call_args.args[0][0] == str(exe)


@pytest.mark.skipif(os.name != "nt", reason="Windows executable lookup")
def test_which_batch_file_is_rejected(monkeypatch, tmp_path, run_cli):
    monkeypatch.setattr(tailscale_info.shutil, "which", lambda name: str(tmp_path / "tailscale.bat"))
    assert tailscale_info.get_tailscale_info() == {**EMPTY_INFO, "installed": False}
    run_cli.assert_not_called()


def test_which_relative_path_is_rejected(monkeypatch, run_cli):
    monkeypatch.setattr(tailscale_info.shutil, "which", lambda name: "tailscale.exe")
    assert tailscale_info.get_tailscale_info() == {**EMPTY_INFO, "installed": False}
    run_cli.assert_not_called()


def test_running_with_dns_and_ipv4_addresses(run_cli):
    run_cli.return_value = status_result("Running", Self={
        "DNSName": "host.tail1234.ts.net.",
        "TailscaleIPs": ["100.101.102.103", "fd7a:115c::1", "invalid", "100.101.102.104"],
    })

    assert tailscale_info.get_tailscale_info() == {
        "installed": True,
        "running": True,
        "dns_name": "host.tail1234.ts.net",
        "ips": ["100.101.102.103", "100.101.102.104"],
    }
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if tailscale_info.os.name == "nt" else {}
    run_cli.assert_called_once_with([EXE, "status", "--json"], capture_output=True, timeout=3, **options)


@pytest.mark.parametrize("state", ["NeedsLogin", "NoState"])
def test_not_running(run_cli, state):
    run_cli.return_value = status_result(state)
    assert tailscale_info.get_tailscale_info() == EMPTY_INFO


def test_nonzero_return_code(run_cli):
    result = status_result("Running")
    result.returncode = 1
    run_cli.return_value = result
    assert tailscale_info.get_tailscale_info() == EMPTY_INFO


def test_timeout(run_cli):
    run_cli.side_effect = subprocess.TimeoutExpired([EXE], 3)
    assert tailscale_info.get_tailscale_info() == EMPTY_INFO


def test_bad_json(run_cli):
    run_cli.return_value = subprocess.CompletedProcess([EXE], 0, stdout=b"invalid JSON")
    assert tailscale_info.get_tailscale_info() == EMPTY_INFO


def test_status_cache_expires_after_fifteen_seconds(monkeypatch, run_cli):
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(tailscale_info.time, "monotonic", clock)
    run_cli.return_value = status_result("Running")

    first = tailscale_info.get_tailscale_info()
    clock.return_value = 114.0
    assert tailscale_info.get_tailscale_info() == first
    assert run_cli.call_count == 1

    clock.return_value = 115.0
    run_cli.return_value = status_result("NoState")
    assert tailscale_info.get_tailscale_info() == EMPTY_INFO
    assert run_cli.call_count == 2


def test_not_running_status_is_reread_after_three_seconds(monkeypatch, run_cli):
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(tailscale_info.time, "monotonic", clock)
    run_cli.return_value = status_result("NeedsLogin")

    assert tailscale_info.get_tailscale_info() == EMPTY_INFO
    clock.return_value = 102.9
    tailscale_info.get_tailscale_info()
    assert run_cli.call_count == 1

    clock.return_value = 103.0
    run_cli.return_value = status_result("Running", Self={"TailscaleIPs": ["100.101.102.103"]})
    assert tailscale_info.get_tailscale_info()["running"] is True
    assert run_cli.call_count == 2


@pytest.mark.parametrize("magic_dns, expected", [(False, ""), (True, "host.tail1234.ts.net"), (None, "host.tail1234.ts.net")])
def test_dns_name_dropped_when_magic_dns_is_off(run_cli, magic_dns, expected):
    tailnet = {} if magic_dns is None else {"MagicDNSEnabled": magic_dns}
    run_cli.return_value = status_result("Running", CurrentTailnet=tailnet, Self={
        "DNSName": "host.tail1234.ts.net.",
        "TailscaleIPs": ["100.101.102.103"],
    })

    info = tailscale_info.get_tailscale_info()

    assert info["dns_name"] == expected
    assert info["ips"] == ["100.101.102.103"]


def test_returned_ips_do_not_mutate_cache(run_cli):
    run_cli.return_value = status_result("Running", Self={"TailscaleIPs": ["100.101.102.103"]})

    tailscale_info.get_tailscale_info()["ips"].clear()

    assert tailscale_info.get_tailscale_info()["ips"] == ["100.101.102.103"]
    run_cli.assert_called_once()
