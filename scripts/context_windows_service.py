from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from context_config import AI_STATION_ROOT, ensure_context_dirs  # noqa: E402
from operations import get_windows_service_host_exe, get_windows_service_settings  # noqa: E402


HOST_PROJECT = PROJECT_ROOT / "windows_service_host" / "AIStationContextServiceHost.csproj"
PUBLISH_DIR = ensure_context_dirs().data_dir / "service-host" / "publish"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manage the AI_STATION Context MCP Windows service.")
    parser.add_argument("--startup", choices=("auto", "delayed", "manual"), default="auto")
    parser.add_argument("command", choices=("install", "remove", "start", "stop", "restart", "status", "publish"))
    return parser


def _run(command: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(command, capture_output=True, text=True, check=False)
    if check and completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or f"command failed: {' '.join(command)}"
        raise RuntimeError(detail)
    return completed


def _powershell_json(script: str) -> dict[str, Any]:
    completed = _run(["powershell.exe", "-NoProfile", "-Command", script])
    stdout = completed.stdout.strip()
    return json.loads(stdout) if stdout else {}


def publish_host() -> dict[str, Any]:
    if not HOST_PROJECT.exists():
        raise RuntimeError(f"Windows service host project not found at {HOST_PROJECT}")
    PUBLISH_DIR.mkdir(parents=True, exist_ok=True)
    completed = _run(
        [
            "dotnet",
            "publish",
            str(HOST_PROJECT),
            "-c",
            "Release",
            "-o",
            str(PUBLISH_DIR),
            "--nologo",
        ]
    )
    host_exe = get_windows_service_host_exe()
    if not host_exe.exists():
        raise RuntimeError(f"Published Windows service host was not found at {host_exe}")
    return {
        "status": "ok",
        "project": str(HOST_PROJECT),
        "publish_dir": str(PUBLISH_DIR),
        "host_exe": str(host_exe),
        "stdout": completed.stdout.strip(),
    }


def _service_command_line(host_exe: Path) -> str:
    return f'"{host_exe}" --ai-station-root "{AI_STATION_ROOT}"'


def _service_exists(service_name: str) -> bool:
    completed = subprocess.run(
        ["sc.exe", "query", service_name],
        capture_output=True,
        text=True,
        check=False,
    )
    return completed.returncode == 0 and "SERVICE_NAME" in completed.stdout


def _wait_for_service_state(service_name: str, expected: str, *, timeout_seconds: int = 30) -> dict[str, Any]:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        status = service_status(service_name)
        if status.get("status") == expected:
            return status
        if expected == "not-installed" and not status.get("installed"):
            return status
        time.sleep(1)
    return service_status(service_name)


def service_status(service_name: str | None = None) -> dict[str, Any]:
    settings = get_windows_service_settings()
    service_name = service_name or str(settings.get("service_name", "AIStationContextMCP"))
    script = f"""
$name = '{service_name}'
$svc = Get-Service -Name $name -ErrorAction SilentlyContinue
if (-not $svc) {{
  [pscustomobject]@{{
    installed = $false
    service_name = $name
    status = 'not-installed'
  }} | ConvertTo-Json -Compress -Depth 6
  exit 0
}}
$reg = Get-ItemProperty -Path ("HKLM:\\SYSTEM\\CurrentControlSet\\Services\\" + $name) -ErrorAction SilentlyContinue
[pscustomobject]@{{
  installed = $true
  service_name = $svc.Name
  display_name = $svc.DisplayName
  status = $svc.Status.ToString().ToLowerInvariant()
  start_type = $svc.StartType.ToString().ToLowerInvariant()
  delayed_auto_start = [bool]($reg.DelayedAutostart)
  binary_path = $reg.ImagePath
}} | ConvertTo-Json -Compress -Depth 6
"""
    return _powershell_json(script)


def install_service(*, startup: str) -> dict[str, Any]:
    settings = get_windows_service_settings()
    service_name = str(settings.get("service_name", "AIStationContextMCP"))
    display_name = str(settings.get("display_name", "AI_STATION Context MCP"))
    description = str(settings.get("description", "Canonical semantic context layer for AI_STATION agents."))
    existing = service_status(service_name)
    if existing.get("installed") and existing.get("status") not in {"stopped", "stop_pending"}:
        stop_service()

    publish_payload = publish_host()
    host_exe = get_windows_service_host_exe()
    bin_path = _service_command_line(host_exe)

    if _service_exists(service_name):
        _run(["sc.exe", "config", service_name, "binPath=", bin_path, "DisplayName=", display_name])
    else:
        _run(["sc.exe", "create", service_name, "binPath=", bin_path, "start=", "auto", "DisplayName=", display_name])
    _run(["sc.exe", "description", service_name, description])
    if startup == "delayed":
        _run(["sc.exe", "config", service_name, "start=", "delayed-auto"])
    elif startup == "manual":
        _run(["sc.exe", "config", service_name, "start=", "demand"])
    else:
        _run(["sc.exe", "config", service_name, "start=", "auto"])
    _run(["sc.exe", "failure", service_name, "reset=", "86400", "actions=", "restart/60000/restart/60000/restart/60000"])
    _run(["sc.exe", "failureflag", service_name, "1"])
    return {
        "status": "ok",
        "service": service_status(service_name),
        "publish": publish_payload,
        "host_exe": str(host_exe),
    }


def start_service() -> dict[str, Any]:
    settings = get_windows_service_settings()
    service_name = str(settings.get("service_name", "AIStationContextMCP"))
    _run(["powershell.exe", "-NoProfile", "-Command", f"Start-Service -Name '{service_name}'"])
    return {
        "status": "ok",
        "service": _wait_for_service_state(service_name, "running", timeout_seconds=30),
    }


def stop_service() -> dict[str, Any]:
    settings = get_windows_service_settings()
    service_name = str(settings.get("service_name", "AIStationContextMCP"))
    status = service_status(service_name)
    if not status.get("installed"):
        return {"status": "ok", "service": status}
    if status.get("status") not in {"stopped", "stop_pending"}:
        _run(["powershell.exe", "-NoProfile", "-Command", f"Stop-Service -Name '{service_name}' -Force"])
    return {
        "status": "ok",
        "service": _wait_for_service_state(service_name, "stopped", timeout_seconds=30),
    }


def remove_service() -> dict[str, Any]:
    settings = get_windows_service_settings()
    service_name = str(settings.get("service_name", "AIStationContextMCP"))
    status = service_status(service_name)
    if not status.get("installed"):
        return {"status": "ok", "service": status}
    if status.get("status") != "stopped":
        stop_service()
    _run(["sc.exe", "delete", service_name])
    return {
        "status": "ok",
        "service": _wait_for_service_state(service_name, "not-installed", timeout_seconds=30),
    }


def restart_service() -> dict[str, Any]:
    stop_service()
    return start_service()


def main() -> int:
    args = build_parser().parse_args()
    if args.command == "publish":
        payload = publish_host()
    elif args.command == "install":
        payload = install_service(startup=args.startup)
    elif args.command == "start":
        payload = start_service()
    elif args.command == "stop":
        payload = stop_service()
    elif args.command == "restart":
        payload = restart_service()
    elif args.command == "remove":
        payload = remove_service()
    elif args.command == "status":
        payload = service_status()
    else:  # pragma: no cover - argparse enforces commands
        raise RuntimeError(f"Unsupported command: {args.command}")

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
