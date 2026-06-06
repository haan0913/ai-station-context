from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

from context_config import (
    AI_STATION_ROOT,
    PROJECT_ROOT,
    ensure_context_dirs,
    load_context_json,
)
from operations import (
    get_context_http_settings,
    get_context_log_file,
    get_context_pid_file,
    get_context_python,
    get_context_supervisor_log_file,
    get_context_supervisor_pid_file,
    get_context_supervisor_state_file,
    get_filemind_api_log_file,
    get_filemind_api_pid_file,
    load_operations_config,
    process_exists,
    test_http_endpoint,
)
from runtime import get_shared_service_environment


SUPERVISOR_VERSION = "2026-04-17.station-supervisor.v1"
DEFAULT_HEALTH_PROBE_TIMEOUT_SECONDS = 10
CONTEXT_READY_PROBE_TIMEOUT_SECONDS = 30
CONTEXT_READY_SLOW_WARNING_SECONDS = 5
SERVICE_START_LOCK_WAIT_SECONDS = 240
SERVICE_START_LOCK_STUCK_AFTER_SECONDS = 600
SESSION_START_LOCK_STUCK_AFTER_SECONDS = 900
SESSION_START_LOCK_FILE_NAME = "session_start.lock"
SESSION_START_REASON = "session-start"


@dataclass(frozen=True)
class StartAction:
    command: tuple[str, ...]
    cwd: str | None = None
    background: bool = False
    log_path: str | None = None
    pid_file: str | None = None
    timeout_s: int = 120
    env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class StartProvider:
    provider_id: str
    provider_type: str
    start_actions: tuple[StartAction, ...]
    available: bool = True
    unavailable_message: str | None = None
    recovery_message: str | None = None
    duplicate_listener_urls: tuple[str, ...] = ()


@dataclass(frozen=True)
class ServiceDefinition:
    service_id: str
    health_urls: tuple[str, ...]
    depends_on: tuple[str, ...] = ()
    start_actions: tuple[StartAction, ...] = ()
    start_providers: tuple[StartProvider, ...] = ()
    probe_timeouts: dict[str, int] = field(default_factory=dict)
    slow_warning_thresholds: dict[str, float] = field(default_factory=dict)
    lazy: bool = False
    startup_timeout_s: int = 60
    liveness_interval_s: int = 15
    failure_threshold: int = 2
    start_lock_wait_s: int = SERVICE_START_LOCK_WAIT_SECONDS
    start_lock_stuck_after_s: int = SERVICE_START_LOCK_STUCK_AFTER_SECONDS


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


def _safe_lock_name(service_id: str) -> str:
    return "".join(
        character if character.isalnum() or character in {"-", "_"} else "_"
        for character in service_id
    )


def _service_start_lock_path(
    service_id: str, service_state_dir: Path | None = None
) -> Path:
    state_dir = service_state_dir or ensure_context_dirs().service_state_dir
    return state_dir / f"{_safe_lock_name(service_id)}.startup.lock"


def _session_start_lock_path(service_state_dir: Path | None = None) -> Path:
    state_dir = service_state_dir or ensure_context_dirs().service_state_dir
    return state_dir / SESSION_START_LOCK_FILE_NAME


def _read_lock_payload(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _describe_service_start_lock(
    path: Path, *, stuck_after_seconds: int
) -> dict[str, Any]:
    payload = _read_lock_payload(path)
    if payload is None:
        return {
            "status": "invalid" if path.exists() else "idle",
            "lock_file": str(path),
        }

    raw_pid = payload.get("pid")
    try:
        pid = int(raw_pid)
    except (TypeError, ValueError):
        return {
            "status": "invalid",
            "lock_file": str(path),
            "payload": payload,
            "message": "Lock payload is missing a valid pid.",
        }

    started_at = _parse_iso_datetime(payload.get("started_at"))
    age_seconds = None
    if started_at is not None:
        age_seconds = max(
            0.0, (datetime.now().astimezone() - started_at).total_seconds()
        )

    running = process_exists(pid)
    status = "running" if running else "stale"
    message = None
    if running and age_seconds is not None and age_seconds > stuck_after_seconds:
        status = "stuck"
        message = (
            f"Lock owner has been running for {int(age_seconds)}s, "
            f"exceeding the {stuck_after_seconds}s service startup budget."
        )

    result: dict[str, Any] = {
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


def _command_line_looks_like_session_start(payload: dict[str, Any]) -> bool:
    command = str(payload.get("command") or "").lower().replace("\\", "/")
    return "context_ops.py" in command and "session-start" in command


def _describe_session_start_lock(
    service_state_dir: Path | None = None,
) -> dict[str, Any]:
    path = _session_start_lock_path(service_state_dir)
    status = _describe_service_start_lock(
        path, stuck_after_seconds=SESSION_START_LOCK_STUCK_AFTER_SECONDS
    )
    status["label"] = "session-start"
    return status


class ServiceStartLock:
    def __init__(
        self, service_id: str, *, reason: str, path: Path | None = None
    ) -> None:
        self.service_id = service_id
        self.reason = reason
        self.path = path or _service_start_lock_path(service_id)
        self.payload: dict[str, Any] | None = None

    def try_acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "pid": os.getpid(),
            "service_id": self.service_id,
            "reason": self.reason,
            "started_at": _now_iso(),
            "command": " ".join(sys.argv),
        }
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False

        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        self.payload = payload
        return True

    def release(self) -> None:
        current = _read_lock_payload(self.path)
        if not current or current.get("pid") == os.getpid():
            self.path.unlink(missing_ok=True)

    def __enter__(self) -> "ServiceStartLock":
        if not self.try_acquire():
            raise RuntimeError(
                f"{self.service_id}: service startup lock is already held."
            )
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def _read_pid_file(path: Path) -> int | None:
    if not path.exists():
        return None
    raw_pid = path.read_text(encoding="utf-8", errors="replace").strip()
    if not raw_pid:
        return None
    try:
        return int(raw_pid)
    except ValueError:
        return None


def _terminate_process(pid: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
            check=False,
        )
        return
    try:
        os.kill(pid, 9)
    except OSError:
        return


def _url_has_tcp_listener(url: str, *, timeout_seconds: float = 0.5) -> bool:
    parsed = urlparse(url)
    host = parsed.hostname
    port = parsed.port
    if not host or port is None:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout_seconds):
            return True
    except OSError:
        return False


def _provider_order_env_for_service(service_id: str) -> str:
    normalized = "".join(
        character if character.isalnum() else "_" for character in service_id
    ).upper()
    return f"AI_STATION_{normalized}_PROVIDER_ORDER"


def _parse_provider_order(raw_value: str | None) -> tuple[str, ...]:
    if not raw_value:
        return ()
    return tuple(item.strip().lower() for item in raw_value.split(",") if item.strip())


def _ordered_start_providers(
    service_id: str,
    providers: tuple[StartProvider, ...],
    *,
    default_order: tuple[str, ...] = (),
) -> tuple[StartProvider, ...]:
    if not providers:
        return providers

    raw_order = os.environ.get(_provider_order_env_for_service(service_id))
    requested_order = _parse_provider_order(raw_order) or default_order
    if not requested_order:
        return providers

    provider_map = {provider.provider_id.lower(): provider for provider in providers}
    ordered: list[StartProvider] = []
    for provider_id in requested_order:
        provider = provider_map.get(provider_id)
        if provider is not None and provider not in ordered:
            ordered.append(provider)
    for provider in providers:
        if provider not in ordered:
            ordered.append(provider)
    return tuple(ordered)


def _qdrant_native_sidecar_config_path() -> Path:
    return Path(
        os.environ.get(
            "AI_STATION_QDRANT_NATIVE_CONFIG",
            str(
                AI_STATION_ROOT
                / "projects"
                / "native_desktop"
                / "qdrant_sidecar"
                / "config.yaml"
            ),
        )
    )


def _qdrant_native_sidecar_binary_path() -> Path:
    return Path(
        os.environ.get(
            "AI_STATION_QDRANT_NATIVE_EXE",
            str(
                AI_STATION_ROOT
                / "projects"
                / "native_desktop"
                / "qdrant_sidecar"
                / "bin"
                / "qdrant.exe"
            ),
        )
    )


def _qdrant_native_provider(qdrant_ready_url: str) -> StartProvider:
    binary_path = _qdrant_native_sidecar_binary_path()
    config_path = _qdrant_native_sidecar_config_path()
    missing: list[str] = []
    if not binary_path.exists():
        missing.append(f"native qdrant executable not found at {binary_path}")
    if not config_path.exists():
        missing.append(f"native qdrant config not found at {config_path}")

    unavailable_message = "; ".join(missing) if missing else None
    return StartProvider(
        provider_id="native",
        provider_type="native-sidecar",
        available=not missing,
        unavailable_message=unavailable_message,
        recovery_message=(
            "Native Qdrant sidecar start was not used. Restore the Task 188 canonical qdrant.exe artifact/config "
            "at C:\\AI_STATION\\projects\\native_desktop\\qdrant_sidecar or set "
            "AI_STATION_QDRANT_NATIVE_EXE and AI_STATION_QDRANT_NATIVE_CONFIG. Use the native snapshot/config "
            "rollback path from the Task 187 cutover contract; legacy container rollback is not part of the Qdrant path."
        ),
        duplicate_listener_urls=(qdrant_ready_url,),
        start_actions=(
            StartAction(
                command=(
                    str(binary_path),
                    "--config-path",
                    str(config_path),
                    "--disable-telemetry",
                ),
                cwd=str(config_path.parent),
                background=True,
                log_path=str(ensure_context_dirs().log_dir / "qdrant_native.log"),
                pid_file=str(
                    ensure_context_dirs().service_state_dir / "qdrant_native.pid"
                ),
                timeout_s=240,
            ),
        ),
    )


def _service_metadata() -> dict[str, Any]:
    return load_operations_config().get("station_supervisor", {})


def build_default_service_definitions() -> dict[str, ServiceDefinition]:
    ensure_context_dirs()
    services = load_context_json("services.json").get("services", {})
    runtime_env = get_shared_service_environment()
    context_settings = get_context_http_settings()
    qdrant_url = str(
        services.get("qdrant-shared", {}).get("url", "http://127.0.0.1:6333")
    ).rstrip("/")
    mem0_service_url = str(
        services.get("mem0-memory", {}).get("service_url", "http://127.0.0.1:8060")
    ).rstrip("/")
    mem0_mcp_url = str(
        services.get("mem0-memory", {}).get("mcp_url", "http://127.0.0.1:8061/mcp")
    ).rstrip("/")
    filemind_health_url = str(
        services.get("filemind-api", {}).get(
            "health_url", "http://127.0.0.1:8072/api/health"
        )
    )
    x_api_url = str(services.get("x-api", {}).get("url", "http://127.0.0.1:8000/mcp"))

    mem0_root = AI_STATION_ROOT / "projects" / "source" / "mem0"
    mem0_scripts_dir = AI_STATION_ROOT / "projects" / "source" / "mem0" / "scripts"
    mem0_data_dir = mem0_root / "data"
    mem0_python = mem0_root / ".venv" / "Scripts" / "python.exe"
    filemind_root = AI_STATION_ROOT / "filemind"
    context_server_script = (
        PROJECT_ROOT / "scripts" / "ai_station_context_mcp_server.py"
    )
    context_python = str(get_context_python())

    return {
        "qdrant-shared": ServiceDefinition(
            service_id="qdrant-shared",
            health_urls=(f"{qdrant_url}/readyz",),
            start_providers=_ordered_start_providers(
                "qdrant-shared",
                (
                    _qdrant_native_provider(f"{qdrant_url}/readyz"),
                ),
                default_order=("native",),
            ),
            startup_timeout_s=180,
            liveness_interval_s=20,
            failure_threshold=2,
        ),
        "mem0-memory": ServiceDefinition(
            service_id="mem0-memory",
            health_urls=(f"{mem0_service_url}/health", mem0_mcp_url),
            depends_on=(),
            start_actions=(
                StartAction(
                    command=(
                        str(mem0_python),
                        "-m",
                        "uvicorn",
                        "memory_service:app",
                        "--app-dir",
                        str(mem0_scripts_dir),
                        "--host",
                        "127.0.0.1",
                        "--port",
                        "8060",
                    ),
                    cwd=str(mem0_scripts_dir),
                    background=True,
                    log_path=str(mem0_data_dir / "service.supervisor.log"),
                    pid_file=str(mem0_data_dir / "memory_service.pid"),
                    env=runtime_env,
                ),
                StartAction(
                    command=(
                        str(mem0_python),
                        str(mem0_scripts_dir / "mem0_mcp_server.py"),
                        "--transport",
                        "http",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        "8061",
                    ),
                    cwd=str(mem0_scripts_dir),
                    background=True,
                    log_path=str(mem0_data_dir / "memory_mcp.supervisor.log"),
                    pid_file=str(mem0_data_dir / "memory_mcp.pid"),
                    env=runtime_env,
                ),
            ),
            startup_timeout_s=90,
            liveness_interval_s=20,
            failure_threshold=2,
        ),
        "filemind-api": ServiceDefinition(
            service_id="filemind-api",
            health_urls=(filemind_health_url,),
            depends_on=("qdrant-shared",),
            start_actions=(
                StartAction(
                    command=(
                        context_python,
                        "-m",
                        "uvicorn",
                        "api:app",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        "8072",
                        "--app-dir",
                        str(filemind_root),
                    ),
                    cwd=str(filemind_root),
                    background=True,
                    log_path=str(get_filemind_api_log_file()),
                    pid_file=str(get_filemind_api_pid_file()),
                    env=runtime_env,
                ),
            ),
            startup_timeout_s=60,
            liveness_interval_s=20,
            failure_threshold=2,
        ),
        "ai-station-context": ServiceDefinition(
            service_id="ai-station-context",
            health_urls=(context_settings["health_url"], context_settings["ready_url"]),
            depends_on=("qdrant-shared", "mem0-memory", "filemind-api"),
            start_actions=(
                StartAction(
                    command=(
                        context_python,
                        str(context_server_script),
                        "--transport",
                        "http",
                        "--host",
                        str(context_settings["host_address"]),
                        "--port",
                        str(context_settings["port"]),
                        "--mcp-path",
                        str(context_settings["mcp_path"]),
                        "--log-level",
                        "info",
                    ),
                    cwd=str(PROJECT_ROOT),
                    background=True,
                    log_path=str(get_context_log_file()),
                    pid_file=str(get_context_pid_file()),
                    env=runtime_env,
                ),
            ),
            probe_timeouts={
                context_settings["ready_url"]: CONTEXT_READY_PROBE_TIMEOUT_SECONDS,
            },
            slow_warning_thresholds={
                context_settings["ready_url"]: CONTEXT_READY_SLOW_WARNING_SECONDS,
            },
            startup_timeout_s=120,
            liveness_interval_s=15,
            failure_threshold=1,
        ),
        "x-api": ServiceDefinition(
            service_id="x-api",
            health_urls=(x_api_url,),
            lazy=True,
            startup_timeout_s=30,
            liveness_interval_s=30,
            failure_threshold=3,
        ),
    }


class StationSupervisor:
    def __init__(
        self,
        *,
        services: dict[str, ServiceDefinition] | None = None,
        state_path: Path | None = None,
        log_path: Path | None = None,
    ) -> None:
        self.services = services or build_default_service_definitions()
        self.state_path = state_path or get_context_supervisor_state_file()
        self.log_path = log_path or get_context_supervisor_log_file()
        self.metadata = _service_metadata()
        self.state = self._load_state()

    def _load_state(self) -> dict[str, Any]:
        if self.state_path.exists():
            try:
                payload = json.loads(
                    self.state_path.read_text(encoding="utf-8", errors="replace")
                )
                if isinstance(payload, dict):
                    payload.setdefault("services", {})
                    return payload
            except json.JSONDecodeError:
                pass
        return {
            "supervisor_version": SUPERVISOR_VERSION,
            "service_name": self.metadata.get("service_name", "AIStationSupervisor"),
            "services": {},
        }

    def _write_state(self, *, mode: str, managed_services: Iterable[str]) -> None:
        self.state["supervisor_version"] = SUPERVISOR_VERSION
        self.state["service_name"] = self.metadata.get(
            "service_name", "AIStationSupervisor"
        )
        self.state["display_name"] = self.metadata.get(
            "display_name", "AI_STATION Station Supervisor"
        )
        self.state["updated_at"] = _now_iso()
        self.state["mode"] = mode
        self.state["managed_services"] = list(managed_services)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(
            json.dumps(self.state, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def _write_log(self, message: str) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"[{_now_iso()}] {message}\n")

    def dependency_order(
        self, service_ids: Iterable[str] | None = None, *, include_lazy: bool = True
    ) -> list[str]:
        roots = (
            list(service_ids) if service_ids is not None else list(self.services.keys())
        )
        seen: set[str] = set()
        visiting: set[str] = set()
        ordered: list[str] = []

        def visit(service_id: str) -> None:
            if service_id not in self.services:
                raise RuntimeError(f"Unknown station supervisor service: {service_id}")
            if service_id in seen:
                return
            if service_id in visiting:
                raise RuntimeError(
                    f"Cycle detected in station supervisor dependencies at {service_id}"
                )
            visiting.add(service_id)
            spec = self.services[service_id]
            for dependency in spec.depends_on:
                visit(dependency)
            visiting.remove(service_id)
            seen.add(service_id)
            if include_lazy or not spec.lazy or service_id in roots:
                ordered.append(service_id)

        for service_id in roots:
            visit(service_id)
        return ordered

    def _start_providers_for_spec(
        self, spec: ServiceDefinition
    ) -> tuple[StartProvider, ...]:
        if spec.start_providers:
            return spec.start_providers
        if spec.start_actions:
            return (
                StartProvider(
                    provider_id="legacy",
                    provider_type="legacy",
                    start_actions=spec.start_actions,
                    recovery_message="Legacy start action failed; inspect the supervisor log for command output.",
                ),
            )
        return ()

    def _provider_statuses(self, spec: ServiceDefinition) -> list[dict[str, Any]]:
        return [
            {
                "provider_id": provider.provider_id,
                "provider_type": provider.provider_type,
                "available": provider.available,
                "unavailable_message": provider.unavailable_message,
                "action_count": len(provider.start_actions),
            }
            for provider in self._start_providers_for_spec(spec)
        ]

    def _probe_service(self, service_id: str) -> dict[str, Any]:
        spec = self.services[service_id]
        checks = [self._probe_url_check(spec, url) for url in spec.health_urls]
        ok_count = sum(1 for item in checks if item["ok"])
        if not checks:
            status = "unknown"
        elif ok_count == len(checks):
            status = "ok"
        elif ok_count:
            status = "degraded"
        else:
            status = "failed"

        state_entry = dict(self.state.get("services", {}).get(service_id, {}))
        return {
            "service_id": service_id,
            "status": status,
            "lazy": spec.lazy,
            "depends_on": list(spec.depends_on),
            "start_supported": bool(self._start_providers_for_spec(spec)),
            "start_providers": self._provider_statuses(spec),
            "checks": checks,
            "failure_count": int(state_entry.get("failure_count", 0) or 0),
            "last_error": state_entry.get("last_error"),
            "last_start_attempt_at": state_entry.get("last_start_attempt_at"),
            "last_healthy_at": state_entry.get("last_healthy_at"),
        }

    def _probe_url_check(self, spec: ServiceDefinition, url: str) -> dict[str, Any]:
        timeout_seconds = int(
            spec.probe_timeouts.get(url, DEFAULT_HEALTH_PROBE_TIMEOUT_SECONDS)
        )
        started = time.perf_counter()
        ok = self._probe_url(url, timeout_seconds=timeout_seconds)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
        payload: dict[str, Any] = {
            "url": url,
            "ok": ok,
            "timeout_seconds": timeout_seconds,
            "elapsed_ms": elapsed_ms,
        }
        slow_threshold = spec.slow_warning_thresholds.get(url)
        if ok and slow_threshold is not None and elapsed_ms > slow_threshold * 1000:
            payload.update(
                {
                    "warning": "slow-ready",
                    "severity": "warning",
                    "slow_threshold_seconds": slow_threshold,
                    "summary": (
                        f"{spec.service_id} ready probe was slow-ready but successful "
                        f"({elapsed_ms / 1000:.1f}s > {slow_threshold:.1f}s)."
                    ),
                }
            )
        return payload

    def _probe_url(
        self, url: str, *, timeout_seconds: int = DEFAULT_HEALTH_PROBE_TIMEOUT_SECONDS
    ) -> bool:
        return test_http_endpoint(url, timeout_seconds=timeout_seconds)

    def status(
        self, service_ids: Iterable[str] | None = None, *, include_lazy: bool = True
    ) -> dict[str, Any]:
        order = self.dependency_order(
            service_ids=service_ids, include_lazy=include_lazy
        )
        payload = {service_id: self._probe_service(service_id) for service_id in order}
        return {
            "status": "ok",
            "supervisor_version": SUPERVISOR_VERSION,
            "service_name": self.metadata.get("service_name", "AIStationSupervisor"),
            "display_name": self.metadata.get(
                "display_name", "AI_STATION Station Supervisor"
            ),
            "dependency_order": order,
            "services": payload,
            "state_file": str(self.state_path),
            "log_file": str(self.log_path),
            "pid_file": str(get_context_supervisor_pid_file()),
        }

    def _service_state(self, service_id: str) -> dict[str, Any]:
        services = self.state.setdefault("services", {})
        entry = services.setdefault(service_id, {})
        return entry

    def _prepare_background_action(self, action: StartAction) -> None:
        if not action.pid_file:
            return
        pid_file = Path(action.pid_file)
        pid = _read_pid_file(pid_file)
        if pid is None:
            pid_file.unlink(missing_ok=True)
            return
        if not process_exists(pid):
            pid_file.unlink(missing_ok=True)
            return
        _terminate_process(pid)
        pid_file.unlink(missing_ok=True)

    def _guard_provider_start(self, service_id: str, provider: StartProvider) -> None:
        listener_urls = [
            url
            for url in provider.duplicate_listener_urls
            if _url_has_tcp_listener(url)
        ]
        if not listener_urls:
            return
        recovery = (
            provider.recovery_message
            or "Stop the existing listener or use a different provider."
        )
        raise RuntimeError(
            f"{service_id}: refusing {provider.provider_id} provider start because {', '.join(listener_urls)} "
            "already has a TCP listener while service health is not OK; this prevents duplicate listeners. "
            f"{recovery}"
        )

    def _run_action(self, service_id: str, action: StartAction) -> dict[str, Any]:
        env = os.environ.copy()
        env.update(action.env)
        command = list(action.command)
        self._write_log(f"{service_id}: starting {' '.join(command)}")
        if action.background:
            self._prepare_background_action(action)
            log_path = Path(action.log_path) if action.log_path else None
            log_handle = None
            if log_path is not None:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_handle = log_path.open("a", encoding="utf-8")
            try:
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                process = subprocess.Popen(
                    command,
                    cwd=action.cwd,
                    stdout=log_handle or subprocess.DEVNULL,
                    stderr=subprocess.STDOUT if log_handle else subprocess.DEVNULL,
                    text=True,
                    creationflags=creationflags,
                    env=env,
                )
            finally:
                if log_handle is not None:
                    log_handle.close()
            if action.pid_file:
                Path(action.pid_file).write_text(str(process.pid), encoding="utf-8")
            return {"status": "started", "pid": process.pid, "command": command}

        try:
            completed = subprocess.run(
                command,
                cwd=action.cwd,
                capture_output=True,
                text=True,
                check=False,
                env=env,
                timeout=action.timeout_s,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"{service_id}: start action timed out after {action.timeout_s}s: {' '.join(command)}"
            ) from exc
        payload = {
            "status": "ok" if completed.returncode == 0 else "failed",
            "returncode": completed.returncode,
            "stdout": completed.stdout.strip(),
            "stderr": completed.stderr.strip(),
            "command": command,
        }
        if completed.returncode != 0:
            detail = (
                payload["stderr"]
                or payload["stdout"]
                or f"command failed: {' '.join(command)}"
            )
            raise RuntimeError(f"{service_id}: {detail}")
        return payload

    def _iter_start_actions(self, spec: ServiceDefinition) -> list[StartAction]:
        actions: list[StartAction] = list(spec.start_actions)
        for provider in spec.start_providers:
            actions.extend(provider.start_actions)
        return actions

    def _stop_background_action(
        self, service_id: str, action: StartAction
    ) -> dict[str, Any]:
        if not action.pid_file:
            return {
                "status": "skipped",
                "reason": "no pid file",
                "command": list(action.command),
            }

        pid_file = Path(action.pid_file)
        pid = _read_pid_file(pid_file)
        if pid is None:
            pid_file.unlink(missing_ok=True)
            return {
                "status": "not-running",
                "pid_file": str(pid_file),
                "reason": "pid file missing or invalid",
            }

        if process_exists(pid):
            _terminate_process(pid)
            status = "stopped"
        else:
            status = "not-running"
        pid_file.unlink(missing_ok=True)
        self._write_log(f"{service_id}: {status} pid {pid} from {pid_file}")
        return {
            "status": status,
            "pid": pid,
            "pid_file": str(pid_file),
            "command": list(action.command),
        }

    def _wait_for_or_acquire_service_start_lock(
        self,
        service_id: str,
        spec: ServiceDefinition,
        *,
        reason: str,
    ) -> tuple[ServiceStartLock | None, dict[str, Any] | None]:
        lock = ServiceStartLock(
            service_id,
            reason=reason,
            path=_service_start_lock_path(service_id, self.state_path.parent),
        )
        deadline = time.time() + max(1, spec.start_lock_wait_s)
        last_lock_status: dict[str, Any] | None = None

        while True:
            if lock.try_acquire():
                return lock, None

            last_lock_status = _describe_service_start_lock(
                lock.path,
                stuck_after_seconds=spec.start_lock_stuck_after_s,
            )
            if last_lock_status["status"] in {"stale", "invalid"}:
                lock.path.unlink(missing_ok=True)
                continue

            live_status = self._probe_service(service_id)
            if live_status["status"] == "ok":
                return None, live_status

            if time.time() >= deadline:
                raise RuntimeError(
                    f"{service_id}: another startup attempt is still running after "
                    f"{spec.start_lock_wait_s}s; lock={last_lock_status}"
                )

            time.sleep(1)

    def _clear_stale_service_start_lock_if_healthy(
        self, service_id: str, spec: ServiceDefinition
    ) -> None:
        lock_path = _service_start_lock_path(service_id, self.state_path.parent)
        if not lock_path.exists():
            return
        lock_status = _describe_service_start_lock(
            lock_path,
            stuck_after_seconds=spec.start_lock_stuck_after_s,
        )
        if lock_status["status"] in {"stale", "invalid"}:
            lock_path.unlink(missing_ok=True)

    def _reject_noncanonical_start_during_session_start(
        self, service_id: str, *, reason: str
    ) -> None:
        if reason == SESSION_START_REASON:
            return
        lock_status = _describe_session_start_lock(self.state_path.parent)
        if lock_status.get("status") not in {"running", "stuck"}:
            return
        payload = dict(lock_status.get("payload") or {})
        if payload and not _command_line_looks_like_session_start(payload):
            return
        pid = lock_status.get("pid")
        raise RuntimeError(
            f"{service_id}: canonical AI_STATION session-start is {lock_status.get('status')} "
            f"(pid {pid}); refusing {reason} start to avoid racing the canonical launch path. "
            r"Wait for C:\AI_STATION\scripts\start_ai_station_session.cmd to finish, or rerun it with repair."
        )

    def ensure_service_started(
        self,
        service_id: str,
        *,
        include_dependencies: bool = True,
        reason: str = "ensure",
    ) -> dict[str, Any]:
        if service_id not in self.services:
            raise RuntimeError(f"Unknown station supervisor service: {service_id}")
        spec = self.services[service_id]
        dependency_results: list[dict[str, Any]] = []
        if include_dependencies:
            for dependency in spec.depends_on:
                dependency_results.append(
                    self.ensure_service_started(
                        dependency, include_dependencies=True, reason=reason
                    )
                )

        live_status = self._probe_service(service_id)
        if live_status["status"] == "ok":
            self._clear_stale_service_start_lock_if_healthy(service_id, spec)
            state_entry = self._service_state(service_id)
            now = _now_iso()
            state_entry["last_probe_at"] = now
            state_entry["status"] = "ok"
            state_entry["failure_count"] = 0
            state_entry["last_error"] = None
            state_entry["last_healthy_at"] = now
            return {
                "service_id": service_id,
                "status": "already-healthy",
                "dependencies": dependency_results,
                "live_status": live_status,
            }
        start_providers = self._start_providers_for_spec(spec)
        if not start_providers:
            raise RuntimeError(f"{service_id}: no start provider is configured.")

        self._reject_noncanonical_start_during_session_start(service_id, reason=reason)
        start_lock, live_status_after_wait = (
            self._wait_for_or_acquire_service_start_lock(
                service_id,
                spec,
                reason=reason,
            )
        )
        if live_status_after_wait is not None:
            state_entry = self._service_state(service_id)
            now = _now_iso()
            state_entry["last_probe_at"] = now
            state_entry["status"] = "ok"
            state_entry["failure_count"] = 0
            state_entry["last_error"] = None
            state_entry["last_healthy_at"] = now
            return {
                "service_id": service_id,
                "status": "already-healthy",
                "dependencies": dependency_results,
                "waited_for_start_lock": True,
                "live_status": live_status_after_wait,
            }

        state_entry = self._service_state(service_id)
        state_entry["last_start_attempt_at"] = _now_iso()
        state_entry["last_reason"] = reason

        action_results: list[dict[str, Any]] = []
        provider_errors: list[str] = []
        try:
            live_status = self._probe_service(service_id)
            if live_status["status"] == "ok":
                state_entry["failure_count"] = 0
                state_entry["last_error"] = None
                state_entry["last_healthy_at"] = _now_iso()
                return {
                    "service_id": service_id,
                    "status": "already-healthy",
                    "dependencies": dependency_results,
                    "waited_for_start_lock": bool(start_lock),
                    "live_status": live_status,
                }
            for provider in start_providers:
                provider_result: dict[str, Any] = {
                    "provider_id": provider.provider_id,
                    "provider_type": provider.provider_type,
                    "status": "pending",
                    "actions": [],
                }
                action_results.append(provider_result)

                if not provider.available:
                    message = (
                        provider.unavailable_message or "provider is not available"
                    )
                    provider_result["status"] = "unavailable"
                    provider_result["message"] = message
                    provider_errors.append(f"{provider.provider_id}: {message}")
                    self._write_log(
                        f"{service_id}: provider {provider.provider_id} unavailable -> {message}"
                    )
                    continue

                try:
                    self._guard_provider_start(service_id, provider)
                    provider_actions: list[dict[str, Any]] = []
                    for action in provider.start_actions:
                        provider_actions.append(self._run_action(service_id, action))
                    provider_result["actions"] = provider_actions
                    provider_result["status"] = "actions-ran"

                    deadline = time.time() + spec.startup_timeout_s
                    while time.time() < deadline:
                        live_status = self._probe_service(service_id)
                        if live_status["status"] == "ok":
                            state_entry["failure_count"] = 0
                            state_entry["last_error"] = None
                            state_entry["last_healthy_at"] = _now_iso()
                            provider_result["status"] = "started"
                            self._write_log(
                                f"{service_id}: healthy after startup ({reason}) via provider {provider.provider_id}"
                            )
                            return {
                                "service_id": service_id,
                                "status": "started",
                                "provider_id": provider.provider_id,
                                "provider_type": provider.provider_type,
                                "dependencies": dependency_results,
                                "actions": action_results,
                                "live_status": live_status,
                            }
                        time.sleep(1)
                    raise RuntimeError(
                        f"{service_id}: provider {provider.provider_id} failed readiness wait "
                        f"after {spec.startup_timeout_s}s"
                    )
                except Exception as provider_exc:
                    provider_result["status"] = "failed"
                    provider_result["error"] = str(provider_exc)
                    recovery_message = provider.recovery_message
                    if recovery_message:
                        provider_result["recovery_message"] = recovery_message
                    provider_errors.append(f"{provider.provider_id}: {provider_exc}")
                    self._write_log(
                        f"{service_id}: provider {provider.provider_id} failed -> {provider_exc}"
                    )
                    continue

            if provider_errors:
                raise RuntimeError(
                    f"{service_id}: no start provider stabilized service. Provider failures: "
                    + " | ".join(provider_errors)
                )
            raise RuntimeError(
                f"{service_id}: no start provider attempted service startup."
            )
        except Exception as exc:
            state_entry["failure_count"] = (
                int(state_entry.get("failure_count", 0) or 0) + 1
            )
            state_entry["last_error"] = str(exc)
            self._write_log(f"{service_id}: startup failed ({reason}) -> {exc}")
            raise
        finally:
            if start_lock is not None:
                start_lock.release()

    def stop_service(self, service_id: str) -> dict[str, Any]:
        if service_id not in self.services:
            raise RuntimeError(f"Unknown station supervisor service: {service_id}")
        spec = self.services[service_id]
        state_entry = self._service_state(service_id)
        state_entry["last_stop_attempt_at"] = _now_iso()

        action_results: list[dict[str, Any]] = []
        for action in self._iter_start_actions(spec):
            background_result = self._stop_background_action(service_id, action)
            if background_result["status"] != "skipped":
                action_results.append(background_result)

        live_status = self._probe_service(service_id)
        now = _now_iso()
        state_entry["last_probe_at"] = now
        if live_status["status"] == "ok":
            state_entry["status"] = "ok"
            state_entry["last_error"] = (
                "Service still reports healthy after stop attempt; inspect listener ownership before retrying."
            )
            result_status = "still-running"
        else:
            state_entry["status"] = "stopped"
            state_entry["last_error"] = None
            result_status = (
                "stopped"
                if any(result.get("status") == "stopped" for result in action_results)
                else "already-stopped"
            )

        self._write_state(mode="stop", managed_services=[service_id])
        return {
            "service_id": service_id,
            "status": result_status,
            "actions": action_results,
            "live_status": live_status,
        }

    def restart_service(
        self,
        service_id: str,
        *,
        include_dependencies: bool = True,
        reason: str = "manual-restart",
    ) -> dict[str, Any]:
        stop_payload = self.stop_service(service_id)
        if stop_payload.get("status") == "still-running":
            self._write_state(mode="restart", managed_services=[service_id])
            return {
                "service_id": service_id,
                "status": "needs-attention",
                "stop": stop_payload,
                "start": None,
                "message": "Restart aborted because the service still reports healthy after the stop attempt.",
            }

        start_payload = self.ensure_service_started(
            service_id,
            include_dependencies=include_dependencies,
            reason=reason,
        )
        self._write_state(mode="restart", managed_services=[service_id])
        return {
            "service_id": service_id,
            "status": "restarted"
            if start_payload.get("status") in {"started", "already-healthy"}
            else "needs-attention",
            "stop": stop_payload,
            "start": start_payload,
        }

    def repair_service(
        self,
        service_id: str,
        *,
        include_dependencies: bool = True,
        reason: str = "manual-repair",
    ) -> dict[str, Any]:
        if service_id not in self.services:
            raise RuntimeError(f"Unknown station supervisor service: {service_id}")
        spec = self.services[service_id]
        lock_path = _service_start_lock_path(service_id, self.state_path.parent)
        lock_status = _describe_service_start_lock(
            lock_path,
            stuck_after_seconds=spec.start_lock_stuck_after_s,
        )
        lock_repair: dict[str, Any] = {"status": "not-needed", "lock": lock_status}
        if lock_status["status"] in {"stale", "invalid"}:
            lock_path.unlink(missing_ok=True)
            lock_repair = {
                "status": "removed",
                "lock": lock_status,
                "path": str(lock_path),
            }

        start_payload = self.ensure_service_started(
            service_id,
            include_dependencies=include_dependencies,
            reason=reason,
        )
        self._write_state(mode="repair", managed_services=[service_id])
        return {
            "service_id": service_id,
            "status": "repaired"
            if start_payload.get("status") in {"started", "already-healthy"}
            else "needs-attention",
            "lock_repair": lock_repair,
            "start": start_payload,
        }

    def boot_all(self) -> dict[str, Any]:
        order = [
            service_id
            for service_id in self.dependency_order(include_lazy=False)
            if not self.services[service_id].lazy
        ]
        results: list[dict[str, Any]] = []
        for service_id in order:
            results.append(
                self.ensure_service_started(
                    service_id, include_dependencies=False, reason="boot-all"
                )
            )
        snapshot = self.status(order, include_lazy=False)
        self.state["last_boot_all"] = {
            "ran_at": _now_iso(),
            "dependency_order": order,
            "result_count": len(results),
        }
        self._write_state(mode="boot-all", managed_services=order)
        return {
            "status": "ok",
            "dependency_order": order,
            "results": results,
            "snapshot": snapshot,
        }

    def watch(
        self,
        *,
        service_ids: Iterable[str] | None = None,
        poll_seconds: int = 5,
        include_dependencies: bool = True,
        boot_all: bool = False,
        once: bool = False,
    ) -> dict[str, Any]:
        root_services = (
            list(service_ids) if service_ids is not None else ["ai-station-context"]
        )
        managed_order = (
            self.dependency_order(root_services, include_lazy=True)
            if include_dependencies
            else root_services
        )
        self._write_log(f"watch mode started for: {', '.join(managed_order)}")
        boot_payload = self.boot_all() if boot_all else None

        while True:
            cycle: dict[str, Any] = {}
            for service_id in managed_order:
                spec = self.services[service_id]
                live_status = self._probe_service(service_id)
                state_entry = self._service_state(service_id)
                state_entry["last_probe_at"] = _now_iso()
                state_entry["status"] = live_status["status"]
                if live_status["status"] == "ok":
                    state_entry["failure_count"] = 0
                    state_entry["last_error"] = None
                    state_entry["last_healthy_at"] = _now_iso()
                else:
                    state_entry["failure_count"] = (
                        int(state_entry.get("failure_count", 0) or 0) + 1
                    )
                    cooldown_elapsed = True
                    if state_entry.get("last_start_attempt_at"):
                        try:
                            last_attempt = datetime.fromisoformat(
                                str(state_entry["last_start_attempt_at"])
                            )
                            cooldown_elapsed = (
                                datetime.now().astimezone() - last_attempt
                            ).total_seconds() >= max(5, spec.liveness_interval_s)
                        except ValueError:
                            cooldown_elapsed = True
                    if (
                        bool(self._start_providers_for_spec(spec))
                        and int(state_entry.get("failure_count", 0) or 0)
                        >= spec.failure_threshold
                        and cooldown_elapsed
                    ):
                        try:
                            recovery = self.ensure_service_started(
                                service_id,
                                include_dependencies=include_dependencies,
                                reason="watch-recover",
                            )
                            live_status = recovery.get("live_status", live_status)
                            state_entry["status"] = live_status.get("status")
                        except Exception as exc:
                            state_entry["last_error"] = str(exc)
                cycle[service_id] = self._probe_service(service_id)
            self._write_state(mode="watch", managed_services=managed_order)
            payload = {
                "status": "ok",
                "watching": managed_order,
                "boot_all": boot_payload,
                "cycle": cycle,
                "state_file": str(self.state_path),
                "log_file": str(self.log_path),
            }
            if once:
                return payload
            time.sleep(max(1, poll_seconds))
