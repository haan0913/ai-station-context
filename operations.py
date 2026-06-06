from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

from context_config import ensure_context_dirs, load_context_json
from runtime import resolve_context_python

CONTEXT_READY_PROBE_TIMEOUT_SECONDS = 30
CONTEXT_READY_SLOW_WARNING_SECONDS = 5


def _bootstrap_windows_runtime() -> None:
    if os.name != "nt":
        return

    site_packages = Path(sys.prefix) / "Lib" / "site-packages"
    extra_paths = [
        site_packages / "pywin32_system32",
        site_packages / "win32",
        site_packages / "win32" / "lib",
    ]
    existing = [str(path) for path in extra_paths if path.exists()]
    for path in reversed(existing):
        if path not in sys.path:
            sys.path.insert(0, path)
    if existing:
        os.environ["PATH"] = os.pathsep.join(existing + [os.environ.get("PATH", "")])
        add_dll_directory = getattr(os, "add_dll_directory", None)
        if add_dll_directory is not None:
            for path in existing:
                try:
                    add_dll_directory(path)
                except OSError:
                    continue


WINDOWS_SERVICE_STATUS = {
    1: "stopped",
    2: "start_pending",
    3: "stop_pending",
    4: "running",
    5: "continue_pending",
    6: "pause_pending",
    7: "paused",
}


def load_operations_config() -> dict[str, Any]:
    return load_context_json("operations.json")


def get_context_service_registry_entry() -> dict[str, Any]:
    services = load_context_json("services.json").get("services", {})
    entry = dict(services.get("ai-station-context", {}))
    if not entry:
        raise RuntimeError("ai-station-context was not found in services.json")
    return entry


def get_context_http_settings() -> dict[str, Any]:
    entry = get_context_service_registry_entry()
    mcp_url = str(entry.get("url", "http://127.0.0.1:8070/mcp"))
    health_url = str(entry.get("health_url", "http://127.0.0.1:8070/health"))
    ready_url = str(entry.get("ready_url", "http://127.0.0.1:8070/ready"))
    parsed_health = urlparse(health_url)
    parsed_mcp = urlparse(mcp_url)
    return {
        "mcp_url": mcp_url,
        "health_url": health_url,
        "ready_url": ready_url,
        "host_address": parsed_health.hostname or parsed_mcp.hostname or "127.0.0.1",
        "port": int(parsed_health.port or parsed_mcp.port or 8070),
        "mcp_path": parsed_mcp.path or "/mcp",
    }


def get_windows_service_settings() -> dict[str, Any]:
    operations = load_operations_config().get("ai_station_context", {})
    service = dict(operations.get("windows_service", {}))
    if "service_script" in service:
        service["service_script"] = str(Path(str(service["service_script"])).resolve())
    return service


def get_backup_settings() -> dict[str, Any]:
    operations = load_operations_config().get("ai_station_context", {})
    backup = dict(operations.get("backup", {}))
    for key in ("backup_root", "bookmark_db_path"):
        if key in backup:
            backup[key] = str(Path(str(backup[key])).resolve())
    return backup


def get_smoke_settings() -> dict[str, Any]:
    operations = load_operations_config().get("ai_station_context", {})
    return dict(operations.get("smoke", {}))


def get_context_pid_file() -> Path:
    return ensure_context_dirs().service_state_dir / "context_mcp.pid"


def get_context_supervisor_pid_file() -> Path:
    return ensure_context_dirs().service_state_dir / "context_supervisor.pid"


def get_dependency_supervisor_pid_file() -> Path:
    return ensure_context_dirs().service_state_dir / "dependency_supervisor.pid"


def get_context_supervisor_state_file() -> Path:
    return ensure_context_dirs().service_state_dir / "station_supervisor_state.json"


def get_context_supervisor_log_file() -> Path:
    return ensure_context_dirs().log_dir / "station_supervisor.log"


def get_context_log_file() -> Path:
    return ensure_context_dirs().log_dir / "ai_station_context.log"


def get_filemind_api_pid_file() -> Path:
    return ensure_context_dirs().service_state_dir / "filemind_api.pid"


def get_filemind_api_log_file() -> Path:
    return ensure_context_dirs().log_dir / "filemind_api.log"


def get_context_python() -> Path:
    return resolve_context_python()


def get_context_site_packages_dir() -> Path:
    python_exe = get_context_python()
    return python_exe.parent.parent / "Lib" / "site-packages"


def get_windows_service_host_project_dir() -> Path:
    return Path(__file__).resolve().parent / "windows_service_host"


def get_windows_service_host_project_file() -> Path:
    return get_windows_service_host_project_dir() / "AIStationContextServiceHost.csproj"


def get_windows_service_host_publish_dir() -> Path:
    return ensure_context_dirs().data_dir / "service-host" / "publish"


def get_windows_service_host_exe() -> Path:
    return get_windows_service_host_publish_dir() / "AIStationContextServiceHost.exe"


def get_windows_service_import_pth() -> Path:
    return get_context_site_packages_dir() / "ai_station_context_service_import.pth"


def ensure_windows_service_import_path() -> dict[str, Any]:
    scripts_dir = (Path(__file__).resolve().parent / "scripts").resolve()
    site_packages = get_context_site_packages_dir()
    site_packages.mkdir(parents=True, exist_ok=True)
    pth_path = get_windows_service_import_pth()
    expected = str(scripts_dir)
    current = (
        pth_path.read_text(encoding="utf-8", errors="replace").strip()
        if pth_path.exists()
        else None
    )
    if current != expected:
        pth_path.write_text(expected + "\n", encoding="utf-8")
    return {
        "pth_path": str(pth_path),
        "scripts_dir": expected,
        "status": "ok",
        "updated": current != expected,
    }


def is_windows_admin() -> bool:
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def test_http_endpoint(url: str, timeout_seconds: int = 10) -> bool:
    try:
        response = requests.get(url, timeout=timeout_seconds)
    except requests.RequestException:
        return False
    return response.status_code in {200, 400, 405, 406}


REQUIRED_READY_AUTHORITIES = ("mem0-memory", "filemind-main", "bookmark-library")


def validate_ready_payload(payload: Any) -> tuple[bool, str | None]:
    if not isinstance(payload, dict):
        return False, "Ready payload was not a JSON object."

    status = str(payload.get("status", "unknown"))
    if status != "ok":
        return False, f"Ready payload status was {status!r}, expected 'ok'."

    dataset_statuses = payload.get("dataset_statuses")
    if not isinstance(dataset_statuses, dict) or not dataset_statuses:
        return False, "Ready payload did not expose dataset_statuses."

    missing_dataset_statuses = sorted(
        authority
        for authority in REQUIRED_READY_AUTHORITIES
        if authority not in dataset_statuses
    )
    if missing_dataset_statuses:
        return (
            False,
            f"Ready payload dataset_statuses was missing {missing_dataset_statuses!r}.",
        )

    readiness_summary = payload.get("readiness_summary")
    if not isinstance(readiness_summary, dict):
        return False, "Ready payload did not expose readiness_summary."

    authority_statuses = readiness_summary.get("authority_statuses")
    if not isinstance(authority_statuses, dict) or not authority_statuses:
        return (
            False,
            "Ready payload did not expose readiness_summary.authority_statuses.",
        )

    missing_authority_statuses = sorted(
        authority
        for authority in REQUIRED_READY_AUTHORITIES
        if authority not in authority_statuses
    )
    if missing_authority_statuses:
        return (
            False,
            f"Ready payload authority_statuses was missing {missing_authority_statuses!r}.",
        )

    plan_alignment = payload.get("plan_alignment")
    if (
        not isinstance(plan_alignment, dict)
        or str(plan_alignment.get("status", "unknown")) == "unknown"
    ):
        return False, "Ready payload did not expose a concrete plan_alignment.status."

    return True, None


def probe_ready_payload(
    url: str, timeout_seconds: int = CONTEXT_READY_PROBE_TIMEOUT_SECONDS
) -> tuple[bool, str | None]:
    try:
        response = requests.get(url, timeout=timeout_seconds)
    except requests.RequestException as exc:
        return False, f"Ready probe request failed: {exc}"

    if response.status_code != 200:
        return False, f"Ready probe returned HTTP {response.status_code}."

    try:
        payload = response.json()
    except ValueError as exc:
        return False, f"Ready probe did not return valid JSON: {exc}"

    return validate_ready_payload(payload)


def wait_for_context_http(
    *, require_ready: bool = False, timeout_seconds: int = 60
) -> dict[str, Any]:
    settings = get_context_http_settings()
    deadline = time.time() + timeout_seconds
    last_ready_error: str | None = None
    while time.time() < deadline:
        health_ok = test_http_endpoint(settings["health_url"])
        ready_ok = True
        if require_ready:
            ready_ok, last_ready_error = probe_ready_payload(settings["ready_url"])
        if health_ok and ready_ok:
            payload = {
                "status": "ok",
                "health_url": settings["health_url"],
                "ready_url": settings["ready_url"],
                "mcp_url": settings["mcp_url"],
            }
            if require_ready:
                payload["ready_validation"] = "authoritative"
            return payload
        time.sleep(1)
    payload = {
        "status": "timeout",
        "health_url": settings["health_url"],
        "ready_url": settings["ready_url"],
        "mcp_url": settings["mcp_url"],
    }
    if require_ready and last_ready_error:
        payload["ready_validation_error"] = last_ready_error
    return payload


def read_context_pid() -> int | None:
    pid_file = get_context_pid_file()
    if not pid_file.exists():
        return None
    raw_pid = pid_file.read_text(encoding="utf-8", errors="replace").strip()
    if not raw_pid:
        return None
    try:
        return int(raw_pid)
    except ValueError:
        return None


def process_exists(pid: int) -> bool:
    completed = subprocess.run(
        ["tasklist", "/FI", f"PID eq {pid}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        return False
    return str(pid) in completed.stdout


def query_pid_process_state() -> dict[str, Any]:
    pid = read_context_pid()
    if pid is None:
        return {"pid_file": str(get_context_pid_file()), "pid": None, "running": False}
    return {
        "pid_file": str(get_context_pid_file()),
        "pid": pid,
        "running": process_exists(pid),
    }


def query_supervisor_process_state() -> dict[str, Any]:
    pid_file = get_context_supervisor_pid_file()
    state_file = get_context_supervisor_state_file()
    pid: int | None = None
    if pid_file.exists():
        raw_pid = pid_file.read_text(encoding="utf-8", errors="replace").strip()
        try:
            pid = int(raw_pid)
        except ValueError:
            pid = None
    state: dict[str, Any] | None = None
    if state_file.exists():
        try:
            payload = json.loads(
                state_file.read_text(encoding="utf-8", errors="replace")
            )
            if isinstance(payload, dict):
                state = payload
        except json.JSONDecodeError:
            state = None
    return {
        "pid_file": str(pid_file),
        "state_file": str(state_file),
        "log_file": str(get_context_supervisor_log_file()),
        "pid": pid,
        "running": process_exists(pid) if pid is not None else False,
        "state": state,
    }


def query_windows_service_state() -> dict[str, Any]:
    settings = get_windows_service_settings()
    service_name = str(settings.get("service_name", "AIStationContextMCP"))
    payload = {
        "supported": os.name == "nt",
        "service_name": service_name,
        "installed": False,
        "status": "not-installed",
        "prefer_windows_service": bool(settings.get("prefer_windows_service", True)),
    }
    if os.name != "nt":
        return payload

    try:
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
        completed = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:  # pragma: no cover - depends on Windows runtime
        payload["supported"] = False
        payload["status"] = "unavailable"
        payload["error"] = str(exc)
        return payload

    if completed.returncode != 0:
        payload["status"] = "error"
        payload["error"] = (
            completed.stderr or completed.stdout
        ).strip() or "Get-Service query failed."
        return payload

    stdout = completed.stdout.strip()
    if not stdout:
        return payload
    try:
        details = json.loads(stdout)
    except json.JSONDecodeError as exc:
        payload["status"] = "error"
        payload["error"] = f"invalid service status payload: {exc}"
        payload["stdout"] = stdout
        return payload

    payload.update(details)
    return payload


def get_windows_service_preflight() -> dict[str, Any]:
    scripts_dir = (Path(__file__).resolve().parent / "scripts").resolve()
    host_project = get_windows_service_host_project_file()
    publish_dir = get_windows_service_host_publish_dir()
    host_exe = get_windows_service_host_exe()
    return {
        "supported": os.name == "nt",
        "is_admin": is_windows_admin(),
        "service_script": str(scripts_dir / "context_windows_service.py"),
        "service_script_exists": (scripts_dir / "context_windows_service.py").exists(),
        "host_project": str(host_project),
        "host_project_exists": host_project.exists(),
        "publish_dir": str(publish_dir),
        "published_exe": str(host_exe),
        "published_exe_exists": host_exe.exists(),
        "service_state": query_windows_service_state(),
    }


def query_operator_status(*, probe_http: bool = True) -> dict[str, Any]:
    settings = get_context_http_settings()
    service_state = query_windows_service_state()
    supervisor_state = query_supervisor_process_state()
    process_state = query_pid_process_state()
    health_ok: bool | None = None
    ready_ok: bool | None = None
    ready_elapsed_ms: float | None = None
    ready_warning: str | None = None
    if probe_http:
        health_ok = test_http_endpoint(settings["health_url"])
        ready_started = time.perf_counter()
        ready_ok = test_http_endpoint(
            settings["ready_url"],
            timeout_seconds=CONTEXT_READY_PROBE_TIMEOUT_SECONDS,
        )
        ready_elapsed_ms = round((time.perf_counter() - ready_started) * 1000, 1)
        if ready_ok and ready_elapsed_ms > CONTEXT_READY_SLOW_WARNING_SECONDS * 1000:
            ready_warning = "slow-ready"

    mode = "stopped"
    if service_state.get("installed") and service_state.get("status") in {
        "running",
        "start_pending",
    }:
        mode = "windows-service"
    elif supervisor_state.get("running"):
        mode = "supervisor"
    elif process_state.get("running"):
        mode = "process-launcher"
    elif probe_http and health_ok:
        mode = "http-only"

    return {
        "mode": mode,
        "http": {
            "probed": probe_http,
            "health_ok": health_ok,
            "ready_ok": ready_ok,
            "ready_timeout_seconds": (
                CONTEXT_READY_PROBE_TIMEOUT_SECONDS if probe_http else None
            ),
            "ready_slow_threshold_seconds": (
                CONTEXT_READY_SLOW_WARNING_SECONDS if probe_http else None
            ),
            "ready_elapsed_ms": ready_elapsed_ms,
            "ready_warning": ready_warning,
            **settings,
        },
        "windows_service": service_state,
        "supervisor": supervisor_state,
        "process": process_state,
        "python": str(get_context_python()),
        "log_file": str(get_context_log_file()),
    }


VALID_NON_PREFERRED_OPERATOR_MODES = (
    "windows-service",
    "supervisor",
    "process-launcher",
)


def validate_operator_mode_contract(operator_status: dict[str, Any]) -> dict[str, Any]:
    """Validate the runtime owner against the configured operator contract.

    Windows-service ownership is required only when operations.json explicitly
    prefers the Windows service. In local/non-elevated operator sessions where
    ``prefer_windows_service`` is false, the process launcher and supervisor
    paths are first-class valid runtime owners.
    """

    mode = str(operator_status.get("mode") or "unknown")
    windows_service = operator_status.get("windows_service", {})
    if not isinstance(windows_service, dict):
        windows_service = {}
    prefer_windows_service = bool(windows_service.get("prefer_windows_service", True))
    accepted_modes = (
        ("windows-service",)
        if prefer_windows_service
        else VALID_NON_PREFERRED_OPERATOR_MODES
    )

    problems: list[str] = []
    if mode not in accepted_modes:
        accepted = ", ".join(accepted_modes)
        if prefer_windows_service:
            problems.append(
                "ai-station-context must run under the Windows service operator mode "
                f"because prefer_windows_service=true, but current mode is {mode!r}."
            )
        else:
            problems.append(
                "ai-station-context must run under one of the non-preferred-service operator modes "
                f"({accepted}) because prefer_windows_service=false, but current mode is {mode!r}."
            )

    return {
        "status": "ok" if not problems else "failed",
        "mode": mode,
        "prefer_windows_service": prefer_windows_service,
        "accepted_modes": list(accepted_modes),
        "problems": problems,
    }
