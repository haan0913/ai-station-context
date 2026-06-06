from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

from context_config import AI_STATION_ROOT, PROJECT_ROOT, ensure_context_dirs
from operations import (
    get_context_python,
    get_context_supervisor_state_file,
    get_dependency_supervisor_pid_file,
    process_exists,
    query_operator_status,
    wait_for_context_http,
)
from station_supervisor import StationSupervisor


SESSION_SERVICE_IDS = ("qdrant-shared", "mem0-memory", "filemind-api", "ai-station-context")
SUPERVISOR_WATCH_SERVICE_IDS = SESSION_SERVICE_IDS
SESSION_START_STUCK_AFTER_SECONDS = 900
SESSION_START_COMMAND_TIMEOUT_SECONDS = 420
OLLAMA_TAGS_URL = "http://127.0.0.1:11434/api/tags"
START_COMMAND = r"C:\AI_STATION\scripts\start_ai_station_session.cmd"
WATCH_COMMAND = r"C:\AI_STATION\scripts\watch_ai_station_status.cmd"
STATUS_COMMAND = (
    r"C:\AI_STATION\venvs\semantic-core\Scripts\python.exe "
    r"C:\AI_STATION\projects\source\ai_station_context\scripts\context_ops.py session-status"
)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _parse_iso_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.astimezone()
    return parsed


def _lock_age_seconds(payload: dict[str, Any]) -> float | None:
    started = _parse_iso_datetime(payload.get("started_at"))
    if started is None:
        return None
    return max(0.0, (datetime.now().astimezone() - started).total_seconds())


def get_session_start_lock_path() -> Path:
    return ensure_context_dirs().service_state_dir / "session_start.lock"


def get_filemind_scan_lock_path() -> Path:
    return AI_STATION_ROOT / "filemind" / ".index" / "scan_full.lock"


def read_lock_payload(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def describe_lock(
    path: Path,
    *,
    label: str,
    stuck_after_seconds: int = SESSION_START_STUCK_AFTER_SECONDS,
) -> dict[str, Any]:
    payload = read_lock_payload(path)
    if payload is None:
        if path.exists():
            return {
                "label": label,
                "status": "invalid",
                "lock_file": str(path),
                "message": "Lock file exists but could not be parsed.",
            }
        return {
            "label": label,
            "status": "idle",
            "lock_file": str(path),
        }

    raw_pid = payload.get("pid")
    try:
        pid = int(raw_pid)
    except (TypeError, ValueError):
        pid = None

    if pid is None:
        return {
            "label": label,
            "status": "invalid",
            "lock_file": str(path),
            "payload": payload,
            "message": "Lock payload is missing a valid pid.",
        }

    running = process_exists(pid)
    age_seconds = _lock_age_seconds(payload)
    status = "running" if running else "stale"
    message = None
    if running and age_seconds is not None and age_seconds > stuck_after_seconds:
        status = "stuck"
        message = (
            f"Lock owner has been running for {int(age_seconds)}s, "
            f"exceeding the {stuck_after_seconds}s startup budget."
        )
    result = {
        "label": label,
        "status": status,
        "lock_file": str(path),
        "pid": pid,
        "payload": payload,
    }
    if age_seconds is not None:
        result["age_seconds"] = round(age_seconds, 1)
    if message:
        result["message"] = message
    return result


def _process_command_line(pid: int) -> str | None:
    if pid <= 0:
        return None
    if os.name == "nt":
        script = (
            f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId={pid}' -ErrorAction SilentlyContinue; "
            "if ($p) { $p.CommandLine }"
        )
        try:
            completed = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", script],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        command_line = (completed.stdout or "").strip()
        return command_line or None

    proc_cmdline = Path("/proc") / str(pid) / "cmdline"
    try:
        return proc_cmdline.read_text(encoding="utf-8", errors="replace").replace("\x00", " ").strip() or None
    except OSError:
        return None


def _is_our_session_start_process(pid: int, payload: dict[str, Any]) -> bool:
    command_line = _process_command_line(pid) or str(payload.get("command") or "")
    lowered = command_line.lower().replace("\\", "/")
    return "ai_station" in lowered and "context_ops.py" in lowered and "session-start" in lowered


def _terminate_process_tree(pid: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, text=True, check=False)
        return
    try:
        os.kill(pid, 9)
    except OSError:
        return


class SessionStartLock:
    def __init__(
        self,
        path: Path | None = None,
        *,
        stuck_after_seconds: int = SESSION_START_STUCK_AFTER_SECONDS,
        repair_stuck: bool = False,
    ) -> None:
        self.path = path or get_session_start_lock_path()
        self.payload: dict[str, Any] | None = None
        self.stuck_after_seconds = stuck_after_seconds
        self.repair_stuck = repair_stuck

    def acquire(self) -> dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "pid": os.getpid(),
            "started_at": _now_iso(),
            "command": " ".join(sys.argv),
        }
        while True:
            try:
                descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                existing = describe_lock(
                    self.path,
                    label="session-start",
                    stuck_after_seconds=self.stuck_after_seconds,
                )
                if existing.get("status") == "running":
                    pid = existing.get("pid")
                    raise RuntimeError(
                        f"AI_STATION session startup is already running (pid {pid}). "
                        f"Wait for it to finish or check {self.path}."
                    )
                if existing.get("status") == "stuck":
                    pid = int(existing.get("pid") or 0)
                    verified_owner = _is_our_session_start_process(pid, dict(existing.get("payload") or {}))
                    if not self.repair_stuck or not verified_owner:
                        raise RuntimeError(
                            f"AI_STATION session startup appears stuck (pid {pid}). "
                            f"Use the repair-capable start shortcut or inspect {self.path}."
                        )
                    _terminate_process_tree(pid)
                    time.sleep(1)
                self.path.unlink(missing_ok=True)
                continue

            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
            self.payload = payload
            return payload

    def release(self) -> None:
        current = read_lock_payload(self.path)
        if not current or current.get("pid") == os.getpid():
            self.path.unlink(missing_ok=True)

    def __enter__(self) -> dict[str, Any]:
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def query_ollama_status() -> dict[str, Any]:
    try:
        response = requests.get(OLLAMA_TAGS_URL, timeout=3)
    except requests.RequestException as exc:
        return {"status": "error", "url": OLLAMA_TAGS_URL, "message": str(exc)}

    payload: dict[str, Any] = {"status": "ok", "url": OLLAMA_TAGS_URL, "http_status": response.status_code}
    try:
        data = response.json()
    except ValueError:
        data = {}
    if isinstance(data, dict) and isinstance(data.get("models"), list):
        payload["model_count"] = len(data["models"])
    return payload


def _ollama_candidates() -> list[Path]:
    candidates: list[Path] = []
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(Path(local_app_data) / "Programs" / "Ollama" / "ollama.exe")
    return [candidate for candidate in candidates if candidate.exists()]


def _detached_process_creationflags() -> int:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    creationflags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    creationflags |= getattr(subprocess, "DETACHED_PROCESS", 0)
    return creationflags


def ensure_ollama_ready(*, timeout_s: int = 45) -> dict[str, Any]:
    current = query_ollama_status()
    if current["status"] == "ok":
        current["startup"] = "already-ready"
        return current

    for candidate in _ollama_candidates():
        subprocess.Popen(
            [str(candidate), "serve"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_detached_process_creationflags(),
        )
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            time.sleep(1)
            current = query_ollama_status()
            if current["status"] == "ok":
                current["startup"] = "started"
                current["path"] = str(candidate)
                return current
        break

    raise RuntimeError(
        "Ollama is required before starting the shared station. "
        "Start Ollama and wait for http://127.0.0.1:11434/api/tags to respond."
    )


def _listening_pids(port: int) -> list[int]:
    try:
        completed = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    if completed.returncode != 0:
        return []

    pids: set[int] = set()
    for raw_line in (completed.stdout or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("TCP"):
            continue
        parts = line.split()
        if len(parts) < 5:
            continue
        local_address = parts[1]
        state = parts[3]
        if state.upper() != "LISTENING":
            continue
        if not local_address.endswith(f":{port}"):
            continue
        try:
            pids.add(int(parts[4]))
        except ValueError:
            continue
    return sorted(pids)


def detect_duplicate_listener_issues() -> list[dict[str, Any]]:
    service_ports = {
        "qdrant-shared-http": 6333,
        "qdrant-shared-grpc": 6334,
        "mem0-service": 8060,
        "mem0-mcp": 8061,
        "ai-station-context": 8070,
        "filemind-api": 8072,
        "ollama": 11434,
    }
    issues: list[dict[str, Any]] = []
    for service_name, port in service_ports.items():
        listeners = _listening_pids(port)
        if len(listeners) <= 1:
            continue
        issues.append(
            {
                "id": f"{service_name}-listener-duplicates",
                "severity": "error",
                "summary": f"Multiple local listeners were detected for {service_name} on port {port}.",
                "details": {"port": port, "pids": listeners},
            }
        )
    return issues


def detect_duplicate_issues() -> list[dict[str, Any]]:
    return detect_duplicate_listener_issues()


def _service_health_issues(station: dict[str, Any]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    services = station.get("services", {})
    for service_id in SESSION_SERVICE_IDS:
        service = dict(services.get(service_id) or {})
        status = str(service.get("status", "unknown"))
        warning_checks = [
            check
            for check in service.get("checks", [])
            if isinstance(check, dict)
            and (
                bool(check.get("warning"))
                or str(check.get("severity", "")).lower() == "warning"
            )
        ]
        for index, warning_check in enumerate(warning_checks, start=1):
            warning_id = str(warning_check.get("warning") or "probe-warning")
            issues.append(
                {
                    "id": f"{service_id}-{warning_id}-{index}",
                    "severity": "warning",
                    "summary": warning_check.get("summary")
                    or f"{service_id} probe warning for {warning_check.get('url')}.",
                    "details": warning_check,
                    "recovery": START_COMMAND,
                }
            )
        if status == "ok":
            continue
        severity = "error" if status in {"failed", "unknown"} else "warning"
        failed_checks = [
            check for check in service.get("checks", []) if isinstance(check, dict) and not bool(check.get("ok"))
        ]
        if failed_checks:
            probe_summary = ", ".join(str(check.get("url")) for check in failed_checks if check.get("url"))
            summary = f"{service_id} is {status}; failed probe(s): {probe_summary}"
        else:
            summary = f"{service_id} is {status}."
        degraded_dependencies: list[dict[str, Any]] = []
        for dependency_id in service.get("depends_on") or []:
            dependency = dict(services.get(str(dependency_id)) or {})
            dependency_status = str(dependency.get("status", "unknown"))
            if dependency_status != "ok":
                degraded_dependencies.append(
                    {
                        "service_id": str(dependency_id),
                        "status": dependency_status,
                        "last_error": dependency.get("last_error"),
                    }
                )
        if degraded_dependencies:
            upstream = ", ".join(
                f"{item['service_id']}={item['status']}" for item in degraded_dependencies
            )
            summary = (
                f"{service_id} is {status} because upstream dependency {upstream}. "
                f"Recovery: run {START_COMMAND} after the upstream dependency is ready."
            )
        issues.append(
            {
                "id": f"{service_id}-health",
                "severity": severity,
                "summary": summary,
                "details": service,
                "upstream_dependencies": degraded_dependencies,
                "recovery": START_COMMAND,
            }
        )
    return issues


def _runtime_health_issues(ollama: dict[str, Any]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    if ollama.get("status") != "ok":
        issues.append(
            {
                "id": "ollama-health",
                "severity": "error",
                "summary": f"ollama is {ollama.get('status', 'unknown')}: {ollama.get('message', 'not ready')}",
                "details": ollama,
            }
        )
    return issues


def build_session_status() -> dict[str, Any]:
    supervisor = StationSupervisor()
    station = supervisor.status(service_ids=SESSION_SERVICE_IDS, include_lazy=False)
    ollama = query_ollama_status()
    operator = query_operator_status()
    duplicate_issues = detect_duplicate_issues()
    startup_lock = describe_lock(get_session_start_lock_path(), label="session-start")
    scan_lock = describe_lock(get_filemind_scan_lock_path(), label="filemind-scan")

    issues = list(duplicate_issues)
    issues.extend(_service_health_issues(station))
    issues.extend(_runtime_health_issues(ollama))
    if startup_lock["status"] == "stuck":
        issues.append(
            {
                "id": "session-start-lock-stuck",
                "severity": "error",
                "summary": "The session startup lock is stuck and needs repair.",
                "details": startup_lock,
            }
        )
    elif startup_lock["status"] == "running" and float(startup_lock.get("age_seconds", 0.0) or 0.0) >= 60:
        issues.append(
            {
                "id": "session-start-lock-running",
                "severity": "warning",
                "summary": "AI_STATION session startup is still running.",
                "details": startup_lock,
            }
        )
    elif startup_lock["status"] in {"invalid", "stale"}:
        issues.append(
            {
                "id": "session-start-lock",
                "severity": "warning",
                "summary": "The session startup lock needs cleanup.",
                "details": startup_lock,
            }
        )
    if scan_lock["status"] in {"invalid", "stale"}:
        issues.append(
            {
                "id": "filemind-scan-lock",
                "severity": "warning",
                "summary": "The FileMind full-scan lock needs cleanup.",
                "details": scan_lock,
            }
        )

    service_statuses = [
        str(station.get("services", {}).get(service_id, {}).get("status", "unknown"))
        for service_id in SESSION_SERVICE_IDS
    ]
    status = "ok"
    hard_failed_statuses = {"failed", "unknown"}
    if (
        ollama["status"] != "ok"
        or any(item in hard_failed_statuses for item in service_statuses)
    ):
        status = "error"
    elif any(item != "ok" for item in service_statuses):
        status = "warning"
    if any(issue.get("severity") == "error" for issue in issues):
        status = "error"
    elif issues and status == "ok":
        status = "warning"

    return {
        "status": status,
        "generated_at": _now_iso(),
        "ollama": ollama,
        "station": station,
        "context_operator": operator,
        "startup_lock": startup_lock,
        "scan_lock": scan_lock,
        "issues": issues,
        "commands": {
            "start": START_COMMAND,
            "watch": WATCH_COMMAND,
            "status": STATUS_COMMAND,
        },
    }


def _run_json_command(
    command: list[str],
    *,
    timeout_seconds: int = SESSION_START_COMMAND_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    try:
        completed = subprocess.run(command, capture_output=True, text=True, check=False, timeout=timeout_seconds)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"command timed out after {timeout_seconds}s: {' '.join(command)}") from exc
    stdout = (completed.stdout or "").strip()
    stderr = (completed.stderr or "").strip()
    try:
        payload = json.loads(stdout) if stdout else {}
    except json.JSONDecodeError:
        payload = {"stdout": stdout}
    if stderr:
        payload["stderr"] = stderr
    payload["returncode"] = completed.returncode
    if completed.returncode != 0:
        raise RuntimeError(payload.get("stderr") or payload.get("stdout") or f"command failed: {' '.join(command)}")
    return payload


def start_context_http(*, require_ready: bool = True) -> dict[str, Any]:
    script = PROJECT_ROOT / "scripts" / "start_mcp_server.ps1"
    extra = ["-RequireReady"] if require_ready else []
    payload = _run_json_command(
        ["powershell.exe", "-ExecutionPolicy", "Bypass", "-File", str(script), *extra],
        timeout_seconds=240,
    )
    wait_payload = wait_for_context_http(require_ready=require_ready, timeout_seconds=60)
    payload["wait"] = wait_payload
    if wait_payload.get("status") != "ok":
        raise RuntimeError(f"ai-station-context failed readiness wait: {wait_payload}")
    return payload


def _supervisor_watches_expected_services(expected_services: tuple[str, ...]) -> bool:
    state_path = get_context_supervisor_state_file()
    if not state_path.exists():
        return False
    try:
        state = json.loads(state_path.read_text(encoding="utf-8", errors="replace"))
    except json.JSONDecodeError:
        return False
    if not isinstance(state, dict):
        return False
    managed_services = state.get("managed_services")
    if not isinstance(managed_services, list):
        return False
    return set(expected_services).issubset({str(service_id) for service_id in managed_services})


def ensure_dependency_supervisor_watch() -> dict[str, Any]:
    pid_file = get_dependency_supervisor_pid_file()
    pid: int | None = None
    if pid_file.exists():
        raw_pid = pid_file.read_text(encoding="utf-8", errors="replace").strip()
        try:
            pid = int(raw_pid)
        except ValueError:
            pid = None
    if isinstance(pid, int) and process_exists(pid):
        if not _supervisor_watches_expected_services(SUPERVISOR_WATCH_SERVICE_IDS):
            _terminate_process_tree(pid)
            time.sleep(1)
        else:
            return {
                "status": "already-running",
                "pid": pid,
                "pid_file": str(pid_file),
                "services": list(SUPERVISOR_WATCH_SERVICE_IDS),
            }

    if isinstance(pid, int) and process_exists(pid):
        return {
            "status": "already-running",
            "pid": pid,
            "pid_file": str(pid_file),
            "services": list(SUPERVISOR_WATCH_SERVICE_IDS),
        }

    if pid_file.exists():
        pid_file.unlink(missing_ok=True)

    log_path = ensure_context_dirs().log_dir / "station_supervisor_process.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    command = [
        str(get_context_python()),
        str(PROJECT_ROOT / "scripts" / "context_supervisor.py"),
        "watch",
        "--poll-seconds",
        "15",
        "--pid-file",
        str(pid_file),
    ]
    for service_id in SUPERVISOR_WATCH_SERVICE_IDS:
        command.extend(["--service", service_id])

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with log_path.open("a", encoding="utf-8") as log_handle:
        process = subprocess.Popen(
            command,
            cwd=str(PROJECT_ROOT),
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            text=True,
            creationflags=creationflags,
        )
    pid_file.write_text(str(process.pid), encoding="utf-8")
    return {
        "status": "started",
        "pid": process.pid,
        "pid_file": str(pid_file),
        "log_file": str(log_path),
        "services": list(SUPERVISOR_WATCH_SERVICE_IDS),
        "command": command,
    }


def run_session_start(
    *,
    repair_stuck_lock: bool = False,
    lock_stuck_after_seconds: int = SESSION_START_STUCK_AFTER_SECONDS,
) -> dict[str, Any]:
    payload: dict[str, Any]
    with SessionStartLock(
        repair_stuck=repair_stuck_lock,
        stuck_after_seconds=lock_stuck_after_seconds,
    ) as lock_payload:
        before = build_session_status()
        blocking_issues = [
            issue
            for issue in before["issues"]
            if issue.get("severity") == "error"
            and str(issue.get("id", "")).startswith("qdrant-shared-")
            and "listener-duplicates" in str(issue.get("id", ""))
        ]
        if blocking_issues:
            raise RuntimeError(
                "Multiple local Qdrant listeners are already bound to native Qdrant ports 6333/6334. "
                "Stop the extra native/local Qdrant process so qdrant-shared can own those ports."
            )

        ollama_start = ensure_ollama_ready()
        supervisor = StationSupervisor()
        service_results = [
            supervisor.ensure_service_started(service_id, include_dependencies=True, reason="session-start")
            for service_id in SESSION_SERVICE_IDS
        ]
        supervisor_watch = ensure_dependency_supervisor_watch()
        context_result = service_results[-1]
        payload = {
            "status": "starting",
            "started_at": lock_payload.get("started_at"),
            "startup_lock": lock_payload,
            "before": before,
            "ollama_start": ollama_start,
            "service_results": service_results,
            "supervisor_watch": supervisor_watch,
            "context_result": context_result,
        }
    after = build_session_status()
    payload["status"] = after["status"]
    payload["after"] = after
    return payload
