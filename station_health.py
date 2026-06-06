from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

from context_config import AI_STATION_ROOT, CONTEXT_CACHE_DIR
from operations import (
    get_context_http_settings,
    probe_ready_payload,
    query_operator_status,
    query_windows_service_state,
    wait_for_context_http,
)
from station_session import (
    build_session_status,
    describe_lock,
    get_filemind_scan_lock_path,
    get_session_start_lock_path,
)


STATUS_RANK = {"ok": 0, "warning": 1, "error": 2}
DEFAULT_TIMEOUT_SECONDS = 4
CONTEXT_READY_TIMEOUT_SECONDS = 30
CONTEXT_READY_SLOW_WARNING_SECONDS = 5
TASKS_JSON = AI_STATION_ROOT / ".taskmaster" / "tasks" / "tasks.json"
DIAGNOSIS_LOCK = AI_STATION_ROOT / ".ai_station" / "locks" / "DIAGNOSIS_REQUIRED"


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def status_rollup(checks: list[dict[str, Any]]) -> str:
    worst = 0
    for check in checks:
        worst = max(worst, STATUS_RANK.get(str(check.get("status", "warning")), 1))
    for status, rank in STATUS_RANK.items():
        if rank == worst:
            return status
    return "warning"


def check(
    check_id: str,
    status: str,
    summary: str,
    *,
    details: dict[str, Any] | None = None,
    runbook: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": check_id,
        "status": status,
        "summary": summary,
    }
    if details:
        payload["details"] = details
    if runbook:
        payload["runbook"] = runbook
    return payload


def http_json_probe(
    url: str,
    *,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    attempts: int = 1,
    retry_delay_seconds: float = 0.5,
) -> dict[str, Any]:
    attempts = max(1, attempts)
    last_payload: dict[str, Any] | None = None
    for attempt in range(1, attempts + 1):
        started = time.perf_counter()
        try:
            response = requests.get(url, timeout=timeout_seconds)
        except requests.RequestException as exc:
            last_payload = {
                "ok": False,
                "url": url,
                "error": str(exc),
                "attempt": attempt,
                "attempts": attempts,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            }
            if attempt < attempts:
                time.sleep(retry_delay_seconds)
                continue
            return last_payload
        payload: dict[str, Any] | None
        try:
            parsed = response.json()
            payload = parsed if isinstance(parsed, dict) else {"value": parsed}
        except ValueError:
            payload = None
        last_payload = {
            "ok": 200 <= response.status_code < 300,
            "url": url,
            "http_status": response.status_code,
            "json": payload,
            "attempt": attempt,
            "attempts": attempts,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        }
        if last_payload["ok"] or attempt >= attempts:
            return last_payload
        time.sleep(retry_delay_seconds)
    return last_payload or {"ok": False, "url": url, "error": "probe did not run", "attempts": attempts}


def _tail_text(value: Any, *, max_chars: int = 2000) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace")
    else:
        text = str(value)
    return text[-max_chars:]


def check_diagnosis_lock() -> dict[str, Any]:
    if DIAGNOSIS_LOCK.exists():
        return check(
            "atlas.diagnosis_lock",
            "error",
            "Atlas diagnosis lock is present; edits should pause until DIAGNOSIS.md is complete and the lock is cleared.",
            details={"lock_file": str(DIAGNOSIS_LOCK)},
            runbook=r"C:\AI_STATION\hub\docs\ATLAS_E2E_ACCEPTANCE_RUNBOOK.md#degradation-procedure",
        )
    return check("atlas.diagnosis_lock", "ok", "No Atlas diagnosis lock is present.")


def _lock_status_to_check(lock: dict[str, Any], *, check_id: str) -> dict[str, Any]:
    status = str(lock.get("status", "unknown"))
    if status == "idle":
        return check(check_id, "ok", f"{lock.get('label', check_id)} lock is idle.", details=lock)
    if status == "running":
        age_seconds = float(lock.get("age_seconds", 0.0) or 0.0)
        severity = "warning" if age_seconds >= 60 else "ok"
        return check(check_id, severity, f"{lock.get('label', check_id)} lock is running.", details=lock)
    severity = "error" if status == "stuck" else "warning"
    return check(check_id, severity, f"{lock.get('label', check_id)} lock is {status}.", details=lock)


def check_runtime_locks() -> list[dict[str, Any]]:
    return [
        _lock_status_to_check(describe_lock(get_session_start_lock_path(), label="session-start"), check_id="lock.session_start"),
        _lock_status_to_check(describe_lock(get_filemind_scan_lock_path(), label="filemind-scan"), check_id="lock.filemind_scan"),
    ]


def check_station_session() -> dict[str, Any]:
    try:
        payload = build_session_status()
    except Exception as exc:
        return check(
            "station.session_status",
            "error",
            f"Session status probe failed: {exc}",
            runbook=r"C:\AI_STATION\scripts\start_ai_station_session.ps1",
        )
    status = str(payload.get("status", "warning"))
    normalized = "ok" if status == "ok" else ("warning" if status == "warning" else "error")
    issue_summaries = [
        {"id": issue.get("id"), "severity": issue.get("severity"), "summary": issue.get("summary")}
        for issue in payload.get("issues", [])
        if isinstance(issue, dict)
    ]
    return check(
        "station.session_status",
        normalized,
        f"Core station session status is {status}.",
        details={
            "generated_at": payload.get("generated_at"),
            "service_statuses": {
                service_id: payload.get("station", {}).get("services", {}).get(service_id, {}).get("status")
                for service_id in ("qdrant-shared", "mem0-memory", "filemind-api", "ai-station-context")
            },
            "ollama": payload.get("ollama"),
            "issues": issue_summaries,
            "commands": payload.get("commands"),
        },
        runbook=r"C:\AI_STATION\scripts\start_ai_station_session.ps1",
    )


def check_qdrant() -> dict[str, Any]:
    probe = http_json_probe("http://127.0.0.1:6333/collections")
    data = probe.get("json") or {}
    collections = []
    try:
        collections = [item.get("name") for item in data.get("result", {}).get("collections", []) if isinstance(item, dict)]
    except AttributeError:
        collections = []
    if probe["ok"]:
        return check(
            "service.qdrant.collections",
            "ok",
            f"Qdrant is reachable with {len(collections)} collection(s).",
            details={"probe": probe, "collections": collections},
        )
    return check("service.qdrant.collections", "error", "Qdrant collections probe failed.", details={"probe": probe})


def check_mem0() -> dict[str, Any]:
    health = http_json_probe("http://127.0.0.1:8060/health")
    autonomy = http_json_probe("http://127.0.0.1:8060/autonomy/status")
    passive = http_json_probe("http://127.0.0.1:8060/passive/status")
    if health["ok"]:
        status = "ok" if autonomy["ok"] else "warning"
        parts = ["Mem0 service health is reachable"]
        if autonomy["ok"]:
            pending = (autonomy.get("json") or {}).get("pending_scope_count")
            parts.append(f"autonomy pending={pending}")
        if passive["ok"]:
            queued = ((passive.get("json") or {}).get("metrics") or {}).get("records_queued")
            parts.append(f"passive queued={queued}")
        return check(
            "service.mem0",
            status,
            "; ".join(parts) + ".",
            details={"health": health, "autonomy": autonomy, "passive": passive},
        )
    return check("service.mem0", "error", "Mem0 service health probe failed.", details={"health": health})


def check_mem0_service_smoke(*, timeout_seconds: int = 180) -> dict[str, Any]:
    """Run the live-service-safe Mem0 smoke test through memory_service_client.py."""

    mem0_root = AI_STATION_ROOT / "projects" / "source" / "mem0"
    python_exe = mem0_root / ".venv" / "Scripts" / "python.exe"
    client_script = mem0_root / "memory_service_client.py"
    command = [str(python_exe), str(client_script), "smoke"]
    if not python_exe.exists():
        return check(
            "service.mem0.smoke",
            "error",
            "Mem0 service smoke could not run because the Mem0 venv python is missing.",
            details={"command": command, "missing": str(python_exe)},
        )
    if not client_script.exists():
        return check(
            "service.mem0.smoke",
            "error",
            "Mem0 service smoke could not run because memory_service_client.py is missing.",
            details={"command": command, "missing": str(client_script)},
        )

    started = time.perf_counter()
    try:
        completed = subprocess.run(
            command,
            cwd=str(mem0_root),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return check(
            "service.mem0.smoke",
            "error",
            f"Mem0 service smoke timed out after {timeout_seconds}s.",
            details={
                "command": command,
                "timeout_seconds": timeout_seconds,
                "stdout_tail": _tail_text(exc.stdout),
                "stderr_tail": _tail_text(exc.stderr),
            },
        )
    except OSError as exc:
        return check(
            "service.mem0.smoke",
            "error",
            f"Mem0 service smoke failed to launch: {exc}",
            details={"command": command, "error": str(exc)},
        )

    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    stdout = completed.stdout or ""
    payload: dict[str, Any] | None = None
    parse_error = None
    try:
        parsed = json.loads(stdout)
        payload = parsed if isinstance(parsed, dict) else {"value": parsed}
    except ValueError as exc:
        parse_error = str(exc)

    checks = (payload or {}).get("checks") if payload else None
    steps = (payload or {}).get("steps") if payload else None
    cleanup = steps.get("cleanup") if isinstance(steps, dict) else None
    cleanup_status = cleanup.get("status") if isinstance(cleanup, dict) else None
    smoke_ok = bool(payload and payload.get("ok") and completed.returncode == 0)

    details: dict[str, Any] = {
        "command": command,
        "returncode": completed.returncode,
        "elapsed_ms": elapsed_ms,
        "smoke_id": (payload or {}).get("smoke_id") if payload else None,
        "checks": checks,
        "cleanup_status": cleanup_status,
    }
    if payload:
        details["payload_ok"] = payload.get("ok")
        if payload.get("error"):
            details["payload_error"] = payload.get("error")
    if parse_error:
        details["parse_error"] = parse_error
        details["stdout_tail"] = _tail_text(stdout)
    if completed.stderr:
        details["stderr_tail"] = _tail_text(completed.stderr)

    if smoke_ok:
        return check(
            "service.mem0.smoke",
            "ok",
            "Mem0 service smoke passed: add/search/list/cleanup succeeded.",
            details=details,
        )

    return check(
        "service.mem0.smoke",
        "error",
        "Mem0 service smoke failed.",
        details=details,
    )


def check_filemind(*, slow_smoke: bool = False) -> dict[str, Any]:
    health = http_json_probe("http://127.0.0.1:8072/api/health", timeout_seconds=8)
    stats = http_json_probe("http://127.0.0.1:8072/api/stats", timeout_seconds=8)
    details: dict[str, Any] = {"health": health, "stats": stats}
    if not health["ok"]:
        health_json = health.get("json") or {}
        upstream_dependency = health_json.get("upstream_dependency")
        recovery = health_json.get("recovery")
        if upstream_dependency:
            summary = (
                f"FileMind API health probe failed because upstream {upstream_dependency} "
                f"is {health_json.get('dependency_status', 'unavailable')}."
            )
            if recovery:
                summary = f"{summary} Recovery: {recovery}"
        else:
            summary = "FileMind API health probe failed."
        return check("service.filemind_api", "error", summary, details=details)
    status = "ok" if stats["ok"] else "warning"
    summary = "FileMind API health is reachable."
    if stats["ok"]:
        summary = (
            f"FileMind API health is reachable; catalog has "
            f"{(stats.get('json') or {}).get('total_files', '?')} file(s)."
        )
    if slow_smoke:
        search = http_json_probe(
            "http://127.0.0.1:8072/api/search?q=Atlas%20Forge%20context&k=3",
            timeout_seconds=45,
        )
        details["search"] = search
        total_found = (search.get("json") or {}).get("total_found")
        if not search["ok"] or int(total_found or 0) <= 0:
            status = "error"
            summary = "FileMind API health is reachable, but search smoke failed."
    return check("service.filemind_api", status, summary, details=details)


def check_context_ready(*, post_reboot: bool = False) -> dict[str, Any]:
    settings = get_context_http_settings()
    health = http_json_probe(settings["health_url"], timeout_seconds=12, attempts=2)
    ready_started = time.perf_counter()
    ready_ok, ready_error = probe_ready_payload(
        settings["ready_url"], timeout_seconds=CONTEXT_READY_TIMEOUT_SECONDS
    )
    ready_elapsed_ms = round((time.perf_counter() - ready_started) * 1000, 1)
    details: dict[str, Any] = {
        "health": health,
        "ready_url": settings["ready_url"],
        "ready_probe": {
            "ok": ready_ok,
            "timeout_seconds": CONTEXT_READY_TIMEOUT_SECONDS,
            "elapsed_ms": ready_elapsed_ms,
            "slow_threshold_seconds": CONTEXT_READY_SLOW_WARNING_SECONDS,
        },
    }
    if ready_error:
        details["ready_error"] = ready_error
    if health["ok"] and ready_ok:
        operator = query_operator_status()
        details["operator"] = {
            "mode": operator.get("mode"),
            "windows_service": operator.get("windows_service"),
            "http": operator.get("http"),
        }
        if post_reboot and operator.get("mode") != "windows-service":
            return check(
                "service.ai_station_context.ready",
                "error",
                "ai-station-context is ready, but ownership is not the Windows service after reboot.",
                details=details,
                runbook=r"C:\AI_STATION\scripts\verify_ai_station_post_reboot.ps1",
            )
        if ready_elapsed_ms > CONTEXT_READY_SLOW_WARNING_SECONDS * 1000:
            return check(
                "service.ai_station_context.ready",
                "warning",
                (
                    "ai-station-context health and ready probes passed, but /ready "
                    f"was slow-ready ({ready_elapsed_ms / 1000:.1f}s)."
                ),
                details=details,
                runbook=r"C:\AI_STATION\scripts\start_ai_station_session.ps1",
            )
        return check(
            "service.ai_station_context.ready",
            "ok",
            "ai-station-context health and ready probes passed.",
            details=details,
        )
    return check(
        "service.ai_station_context.ready",
        "error",
        "ai-station-context health or ready probe failed.",
        details=details,
        runbook=r"C:\AI_STATION\scripts\start_ai_station_session.ps1",
    )


def _iter_tasks(tasks_json: Path) -> tuple[list[dict[str, Any]], str]:
    payload = json.loads(tasks_json.read_text(encoding="utf-8"))
    if isinstance(payload, dict) and "master" in payload:
        tasks = payload.get("master", {}).get("tasks", [])
        return tasks if isinstance(tasks, list) else [], "master"
    if isinstance(payload, dict) and "tasks" in payload:
        tasks = payload.get("tasks", [])
        return tasks if isinstance(tasks, list) else [], "root"
    return [], "unknown"


def check_taskmaster_tasks(tasks_json: Path = TASKS_JSON, *, strict: bool = False) -> dict[str, Any]:
    if not tasks_json.exists():
        return check("taskmaster.dependencies", "warning", "Task Master tasks.json is missing.", details={"tasks_json": str(tasks_json)})
    try:
        tasks, tag = _iter_tasks(tasks_json)
    except Exception as exc:
        return check(
            "taskmaster.dependencies",
            "error",
            f"Task Master tasks.json could not be parsed: {exc}",
            details={"tasks_json": str(tasks_json)},
        )
    def coerce_task_id(value: Any) -> int | None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    ids = {
        task_id
        for task in tasks
        if isinstance(task, dict)
        for task_id in [coerce_task_id(task.get("id"))]
        if task_id is not None
    }
    invalid: list[dict[str, Any]] = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        task_id = task.get("id")
        task_id_int = coerce_task_id(task_id)
        dependencies = task.get("dependencies") or []
        if not isinstance(dependencies, list):
            invalid.append({"id": task_id, "issue": "dependencies field is not a list"})
            continue
        for dependency in dependencies:
            dependency_id = coerce_task_id(dependency)
            if dependency_id is None:
                invalid.append({"id": task_id, "dependency": dependency, "issue": "dependency is not numeric"})
                continue
            if task_id_int is not None and dependency_id == task_id_int:
                invalid.append({"id": task_id, "dependency": dependency_id, "issue": "self dependency"})
            elif dependency_id not in ids:
                invalid.append({"id": task_id, "dependency": dependency_id, "issue": "missing dependency"})
    status = "ok" if not invalid else ("error" if strict else "warning")
    summary = f"Task Master dependency sanity passed for {len(tasks)} task(s)." if not invalid else "Task Master dependency sanity found invalid references."
    return check(
        "taskmaster.dependencies",
        status,
        summary,
        details={"tasks_json": str(tasks_json), "tag": tag, "task_count": len(tasks), "invalid": invalid[:25]},
        runbook=r"C:\AI_STATION\.taskmaster\tasks\tasks.json",
    )


def check_taskmaster_cli() -> dict[str, Any]:
    executable = shutil.which("task-master") or shutil.which("task-master.cmd")
    try:
        completed = subprocess.run(
            [executable or "task-master", "validate-dependencies"],
            cwd=str(AI_STATION_ROOT),
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return check("taskmaster.cli_validate", "warning", f"Task Master CLI validation could not run: {exc}")
    status = "ok" if completed.returncode == 0 else "error"
    output = "\n".join(part.strip() for part in (completed.stdout, completed.stderr) if part and part.strip())
    return check(
        "taskmaster.cli_validate",
        status,
        f"task-master validate-dependencies exited {completed.returncode}.",
        details={"returncode": completed.returncode, "executable": executable, "output_preview": output[:4000]},
    )


def check_bootstrap_cache(*, max_age_hours: float = 24.0) -> dict[str, Any]:
    candidates = sorted(CONTEXT_CACHE_DIR.glob("context_package.*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    if not candidates:
        return check(
            "context.bootstrap_cache",
            "warning",
            "No cached context package was found.",
            details={"cache_dir": str(CONTEXT_CACHE_DIR)},
        )
    newest = candidates[0]
    age_seconds = max(0.0, time.time() - newest.stat().st_mtime)
    status = "ok" if age_seconds <= max_age_hours * 3600 else "warning"
    return check(
        "context.bootstrap_cache",
        status,
        f"Newest cached context package is {round(age_seconds / 3600, 2)} hour(s) old.",
        details={"path": str(newest), "age_seconds": round(age_seconds, 1), "max_age_hours": max_age_hours},
    )


def check_post_reboot_service_ownership() -> dict[str, Any]:
    service = query_windows_service_state()
    operator = query_operator_status()
    wait = wait_for_context_http(require_ready=True, timeout_seconds=20)
    details = {"service": service, "operator": operator, "wait": wait}
    if not service.get("installed"):
        return check("post_reboot.context_service_owner", "error", "ai-station-context Windows service is not installed.", details=details)
    if service.get("status") != "running":
        return check("post_reboot.context_service_owner", "error", "ai-station-context Windows service is not running.", details=details)
    if operator.get("mode") != "windows-service":
        return check("post_reboot.context_service_owner", "error", "ai-station-context is not owned by the Windows service.", details=details)
    if wait.get("status") != "ok":
        return check("post_reboot.context_service_owner", "error", "ai-station-context Windows service did not pass ready wait.", details=details)
    return check("post_reboot.context_service_owner", "ok", "ai-station-context is running and ready under Windows-service ownership.", details=details)


def build_health_report(
    *,
    slow_smoke: bool = False,
    mem0_service_smoke: bool = False,
    include_taskmaster_cli: bool = False,
    post_reboot: bool = False,
    strict_taskmaster: bool = False,
    max_bootstrap_age_hours: float = 24.0,
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    checks.append(check_diagnosis_lock())
    checks.extend(check_runtime_locks())
    checks.append(check_station_session())
    checks.append(check_qdrant())
    checks.append(check_mem0())
    if mem0_service_smoke:
        checks.append(check_mem0_service_smoke())
    checks.append(check_filemind(slow_smoke=slow_smoke))
    checks.append(check_context_ready(post_reboot=post_reboot))
    checks.append(check_taskmaster_tasks(strict=strict_taskmaster))
    if include_taskmaster_cli:
        checks.append(check_taskmaster_cli())
    checks.append(check_bootstrap_cache(max_age_hours=max_bootstrap_age_hours))
    if post_reboot:
        checks.append(check_post_reboot_service_ownership())
    return {
        "status": status_rollup(checks),
        "generated_at": now_iso(),
        "root": str(AI_STATION_ROOT),
        "slow_smoke": slow_smoke,
        "mem0_service_smoke": mem0_service_smoke,
        "include_taskmaster_cli": include_taskmaster_cli,
        "post_reboot": post_reboot,
        "strict_taskmaster": strict_taskmaster,
        "checks": checks,
    }


def render_report(report: dict[str, Any]) -> str:
    color_name = {"ok": "green", "warning": "yellow", "error": "red"}.get(str(report.get("status")), "yellow")
    lines = [
        "AI_STATION lightweight health check",
        f"Updated: {report.get('generated_at')}",
        f"Overall: {report.get('status')} ({color_name})",
        "",
        "Checks:",
    ]
    for item in report.get("checks", []):
        lines.append(f"  {item.get('status', 'warning'):<7} {item.get('id'):<36} {item.get('summary')}")
        runbook = item.get("runbook")
        if runbook and item.get("status") != "ok":
            lines.append(f"          runbook: {runbook}")
    lines.append("")
    lines.append(
        "Tip: add --json for machine-readable output, --slow-smoke for FileMind search smoke, "
        "--mem0-service-smoke for live Mem0 add/search/list/cleanup, "
        "--strict-taskmaster for backlog dependency drift, --post-reboot after a real reboot."
    )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a lightweight AI_STATION health check without repairing services.")
    parser.add_argument("--json", action="store_true", help="Emit compact JSON instead of a readable summary.")
    parser.add_argument("--slow-smoke", action="store_true", help="Include slower search/API smoke probes.")
    parser.add_argument("--mem0-service-smoke", action="store_true", help="Run live Mem0 service add/search/list/cleanup smoke.")
    parser.add_argument("--include-taskmaster-cli", action="store_true", help="Run task-master validate-dependencies in addition to JSON sanity checks.")
    parser.add_argument("--strict-taskmaster", action="store_true", help="Treat Task Master dependency drift as an error instead of a warning.")
    parser.add_argument("--post-reboot", action="store_true", help="Add Windows-service ownership checks meant for Task #122 after a real reboot.")
    parser.add_argument("--fail-on-error", action="store_true", help="Return exit code 1 when the rollup status is error.")
    parser.add_argument("--output", type=Path, help="Optional path to write the full JSON report.")
    parser.add_argument("--max-bootstrap-age-hours", type=float, default=24.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    report = build_health_report(
        slow_smoke=args.slow_smoke,
        mem0_service_smoke=args.mem0_service_smoke,
        include_taskmaster_cli=args.include_taskmaster_cli,
        post_reboot=args.post_reboot,
        strict_taskmaster=args.strict_taskmaster,
        max_bootstrap_age_hours=args.max_bootstrap_age_hours,
    )
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, separators=(",", ":")))
    else:
        print(render_report(report))
    if args.fail_on_error and report.get("status") == "error":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
