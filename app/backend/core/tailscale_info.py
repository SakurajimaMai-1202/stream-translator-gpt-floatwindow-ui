import ipaddress
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from threading import Lock


_CACHE_SECONDS = 15
# A logged-out or failed status is re-read sooner, so the links appear soon after login.
_RETRY_SECONDS = 3
_cache_lock = Lock()
_cached_info = None
_cache_expires_at = 0.0


def _read_tailscale_info() -> dict:
    info = {"installed": False, "running": False, "dns_name": "", "ips": []}
    try:
        windows = os.name == "nt"
        exe = None
        if windows:
            program_files = os.environ.get("ProgramFiles")
            if program_files:
                installed_exe = Path(program_files) / "Tailscale" / "tailscale.exe"
                if installed_exe.is_absolute() and installed_exe.is_file():
                    exe = str(installed_exe)
        if exe is None:
            exe = shutil.which("tailscale")
            if not exe or not Path(exe).is_absolute() or (windows and Path(exe).suffix.lower() != ".exe"):
                return info

        info["installed"] = True
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if windows else {}
        result = subprocess.run([exe, "status", "--json"], capture_output=True, timeout=3, **options)
        if result.returncode != 0:
            return info
        status = json.loads(result.stdout.decode("utf-8", errors="replace"))
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        return info

    if not isinstance(status, dict):
        return info
    info["running"] = status.get("BackendState") == "Running"
    device = status.get("Self")
    if not isinstance(device, dict):
        return info
    dns_name = device.get("DNSName")
    # DNSName is filled even when MagicDNS is off; the name would not resolve then.
    tailnet = status.get("CurrentTailnet")
    magic_dns_off = isinstance(tailnet, dict) and tailnet.get("MagicDNSEnabled") is False
    if isinstance(dns_name, str) and not magic_dns_off:
        info["dns_name"] = dns_name.rstrip(".")
    addresses = device.get("TailscaleIPs")
    if isinstance(addresses, list):
        for address in addresses:
            if isinstance(address, str):
                try:
                    info["ips"].append(str(ipaddress.IPv4Address(address)))
                except ValueError:
                    continue
    return info


def get_tailscale_info() -> dict:
    global _cached_info, _cache_expires_at
    with _cache_lock:
        if _cached_info is None or time.monotonic() >= _cache_expires_at:
            _cached_info = _read_tailscale_info()
            ttl = _CACHE_SECONDS if _cached_info["running"] else _RETRY_SECONDS
            _cache_expires_at = time.monotonic() + ttl
        return {**_cached_info, "ips": _cached_info["ips"].copy()}


def _reset_cache() -> None:
    global _cached_info, _cache_expires_at
    with _cache_lock:
        _cached_info = None
        _cache_expires_at = 0.0
