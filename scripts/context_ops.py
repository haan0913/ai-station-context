from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from context_service import ContextService  # noqa: E402
from operations import (  # noqa: E402
    get_context_python,
    get_windows_service_preflight,
    get_windows_service_settings,
    is_windows_admin,
    query_operator_status,
    query_windows_service_state,
    wait_for_context_http,
)
from station_session import (  # noqa: E402
    SESSION_START_STUCK_AFTER_SECONDS,
    build_session_status,
    run_session_start,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Canonical operator CLI for ai-station-context."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("status")
    subparsers.add_parser("service-status")
    subparsers.add_parser("service-preflight")
    subparsers.add_parser("supervisor-status")
    subparsers.add_parser("supervisor-boot-all")
    subparsers.add_parser("session-status")
    session_start_parser = subparsers.add_parser("session-start")
    session_start_parser.add_argument("--repair-stuck-lock", action="store_true")
    session_start_parser.add_argument(
        "--lock-stuck-after-seconds",
        type=int,
        default=SESSION_START_STUCK_AFTER_SECONDS,
    )

    supervisor_start_parser = subparsers.add_parser("supervisor-start")
    supervisor_start_parser.add_argument("--service", dest="services", action="append")
    supervisor_start_parser.add_argument("--no-dependencies", action="store_true")

    supervisor_stop_parser = subparsers.add_parser("supervisor-stop")
    supervisor_stop_parser.add_argument("--service", dest="services", action="append")

    supervisor_restart_parser = subparsers.add_parser("supervisor-restart")
    supervisor_restart_parser.add_argument(
        "--service", dest="services", action="append"
    )
    supervisor_restart_parser.add_argument("--no-dependencies", action="store_true")

    supervisor_repair_parser = subparsers.add_parser("supervisor-repair")
    supervisor_repair_parser.add_argument("--service", dest="services", action="append")
    supervisor_repair_parser.add_argument("--no-dependencies", action="store_true")

    start_parser = subparsers.add_parser("start")
    start_parser.add_argument("--require-ready", action="store_true")

    subparsers.add_parser("stop")

    restart_parser = subparsers.add_parser("restart")
    restart_parser.add_argument("--require-ready", action="store_true")

    subparsers.add_parser("doctor")

    validate_parser = subparsers.add_parser("validate")
    validate_parser.add_argument("--fail-on-drift", action="store_true")

    backup_parser = subparsers.add_parser("backup")
    backup_parser.add_argument("--label", default="manual")

    restore_parser = subparsers.add_parser("restore")
    restore_parser.add_argument("--backup-dir", type=Path)
    restore_parser.add_argument("--verify-only", action="store_true")

    smoke_parser = subparsers.add_parser("smoke")
    smoke_parser.add_argument("--workers", type=int)
    smoke_parser.add_argument("--iterations", type=int)
    smoke_parser.add_argument("--search-repetitions", type=int)
    smoke_parser.add_argument("--future-timeout-seconds", type=int)
    smoke_parser.add_argument("--suite-timeout-seconds", type=int)

    native_access_parser = subparsers.add_parser("native-access")
    native_access_parser.add_argument("--profile", default="base")
    native_access_parser.add_argument(
        "--session-mode", default="interactive", choices=("interactive", "automation")
    )

    install_parser = subparsers.add_parser("install-service")
    install_parser.add_argument("--start", action="store_true")

    subparsers.add_parser("remove-service")
    return parser


def _run_command(command: list[str]) -> dict[str, Any]:
    completed = subprocess.run(command, capture_output=True, text=True, check=False)
    stdout = completed.stdout.strip()
    stderr = completed.stderr.strip()
    payload: dict[str, Any]
    try:
        payload = json.loads(stdout) if stdout else {}
    except json.JSONDecodeError:
        payload = {"stdout": stdout}
    if stderr:
        payload["stderr"] = stderr
    payload["returncode"] = completed.returncode
    if completed.returncode != 0:
        raise RuntimeError(
            payload.get("stderr")
            or payload.get("stdout")
            or f"command failed: {' '.join(command)}"
        )
    return payload


def _run_powershell(script_name: str, *extra_args: str) -> dict[str, Any]:
    script = PROJECT_ROOT / "scripts" / script_name
    return _run_command(
        [
            "powershell.exe",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            *extra_args,
        ]
    )


def _run_python(script_name: str, *extra_args: str) -> dict[str, Any]:
    script = PROJECT_ROOT / "scripts" / script_name
    return _run_command([str(get_context_python()), str(script), *extra_args])


def _run_service_command(*service_args: str) -> dict[str, Any]:
    settings = get_windows_service_settings()
    service_script = Path(str(settings.get("service_script", "")))
    return _run_command([str(get_context_python()), str(service_script), *service_args])


def main() -> int:
    args = build_parser().parse_args()

    if args.command == "status":
        print(json.dumps(query_operator_status(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "service-status":
        print(json.dumps(query_windows_service_state(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "service-preflight":
        print(json.dumps(get_windows_service_preflight(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "supervisor-status":
        payload = _run_python("context_supervisor.py", "status")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "supervisor-boot-all":
        payload = _run_python("context_supervisor.py", "boot-all")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "session-status":
        print(json.dumps(build_session_status(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "session-start":
        print(
            json.dumps(
                run_session_start(
                    repair_stuck_lock=args.repair_stuck_lock,
                    lock_stuck_after_seconds=args.lock_stuck_after_seconds,
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "supervisor-start":
        extra_args = ["start"]
        if args.services:
            for service_id in args.services:
                extra_args.extend(["--service", service_id])
        if args.no_dependencies:
            extra_args.append("--no-dependencies")
        payload = _run_python("context_supervisor.py", *extra_args)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command in {"supervisor-stop", "supervisor-restart", "supervisor-repair"}:
        supervisor_command = args.command.removeprefix("supervisor-")
        extra_args = [supervisor_command]
        if args.services:
            for service_id in args.services:
                extra_args.extend(["--service", service_id])
        if getattr(args, "no_dependencies", False):
            extra_args.append("--no-dependencies")
        payload = _run_python("context_supervisor.py", *extra_args)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "start":
        extra = ["-RequireReady"] if args.require_ready else []
        payload = _run_powershell("start_mcp_server.ps1", *extra)
        wait_payload = wait_for_context_http(
            require_ready=args.require_ready, timeout_seconds=60
        )
        payload["wait"] = wait_payload
        if wait_payload.get("status") != "ok":
            raise RuntimeError(
                f"ai-station-context failed readiness wait: {wait_payload}"
            )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "stop":
        payload = _run_powershell("stop_mcp_server.ps1")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "restart":
        _run_powershell("stop_mcp_server.ps1")
        extra = ["-RequireReady"] if args.require_ready else []
        payload = _run_powershell("start_mcp_server.ps1", *extra)
        wait_payload = wait_for_context_http(
            require_ready=args.require_ready, timeout_seconds=60
        )
        payload["wait"] = wait_payload
        if wait_payload.get("status") != "ok":
            raise RuntimeError(
                f"ai-station-context failed readiness wait: {wait_payload}"
            )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "doctor":
        service = ContextService()
        payload = {
            "operator_status": query_operator_status(),
            "health": service.get_health_summary(),
            "ready": service.get_ready_summary(),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "validate":
        extra_args = ["--include-mcp-http"]
        if args.fail_on_drift:
            extra_args.append("--fail-on-drift")
        _run_python("ensure_context_ready.py", *extra_args, "--quiet")
        service = ContextService()
        print(
            json.dumps(
                {
                    "status": "ok",
                    "operator_status": query_operator_status(),
                    "health": service.get_health_summary(),
                    "ready": service.get_ready_summary(),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "backup":
        payload = _run_python("context_backup.py", "--label", args.label)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "restore":
        extra_args: list[str] = []
        if args.backup_dir:
            extra_args.extend(["--backup-dir", str(args.backup_dir.resolve())])
        if args.verify_only:
            extra_args.append("--verify-only")
        payload = _run_python("context_restore.py", *extra_args)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "smoke":
        extra_args: list[str] = []
        if args.workers:
            extra_args.extend(["--workers", str(args.workers)])
        if args.iterations:
            extra_args.extend(["--iterations", str(args.iterations)])
        if args.search_repetitions:
            extra_args.extend(["--search-repetitions", str(args.search_repetitions)])
        if args.future_timeout_seconds:
            extra_args.extend(
                ["--future-timeout-seconds", str(args.future_timeout_seconds)]
            )
        if args.suite_timeout_seconds:
            extra_args.extend(
                ["--suite-timeout-seconds", str(args.suite_timeout_seconds)]
            )
        payload = _run_python("context_smoke.py", *extra_args)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "native-access":
        from context_native_access import run_native_access

        payload = run_native_access(
            profile=args.profile, session_mode=args.session_mode
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if payload.get("status") == "ok" else 1

    if args.command == "install-service":
        if not is_windows_admin():
            raise RuntimeError(
                "Windows service installation requires an elevated administrator token."
            )
        _run_service_command("--startup", "delayed", "install")
        if args.start:
            _run_powershell("stop_mcp_server.ps1")
            _run_service_command("start")
            wait_payload = wait_for_context_http(require_ready=True, timeout_seconds=60)
            if wait_payload.get("status") != "ok":
                raise RuntimeError(
                    f"ai-station-context Windows service failed readiness wait: {wait_payload}"
                )
        else:
            wait_payload = None
        print(
            json.dumps(
                {
                    "status": "ok",
                    "service": query_windows_service_state(),
                    "operator_status": query_operator_status(),
                    "wait": wait_payload,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "remove-service":
        service_state = query_windows_service_state()
        if service_state.get("installed"):
            if service_state.get("status") not in {"stopped", "not-installed"}:
                _run_service_command("stop")
            _run_service_command("remove")
        print(
            json.dumps(
                {"status": "ok", "service": query_windows_service_state()},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    raise RuntimeError(f"Unsupported command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
