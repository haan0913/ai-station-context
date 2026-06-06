from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from context_config import ensure_context_dirs  # noqa: E402
from operations import get_context_supervisor_pid_file  # noqa: E402
from station_supervisor import StationSupervisor  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Supervise ai-station-context and its dependency graph for the local AI_STATION stack."
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="watch",
        choices=("watch", "status", "boot-all", "start", "stop", "restart", "repair"),
    )
    parser.add_argument("--poll-seconds", type=int, default=5)
    parser.add_argument("--service", dest="services", action="append")
    parser.add_argument("--no-dependencies", action="store_true")
    parser.add_argument("--boot-all", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument(
        "--pid-file",
        help=(
            "PID file for long-running watch mode. Defaults to the context "
            "supervisor PID file; dependency-only watches should pass their "
            "own PID file so they cannot masquerade as the context supervisor."
        ),
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    ensure_context_dirs()
    supervisor = StationSupervisor()

    if args.command == "status":
        print(
            json.dumps(
                supervisor.status(service_ids=args.services),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "boot-all":
        print(json.dumps(supervisor.boot_all(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "start":
        services = args.services or ["ai-station-context"]
        payload = {
            "status": "ok",
            "results": [
                supervisor.ensure_service_started(
                    service_id,
                    include_dependencies=not args.no_dependencies,
                    reason="manual-start",
                )
                for service_id in services
            ],
        }
        supervisor._write_state(mode="start", managed_services=services)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "stop":
        services = args.services or ["ai-station-context"]
        payload = {
            "status": "ok",
            "results": [supervisor.stop_service(service_id) for service_id in services],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "restart":
        services = args.services or ["ai-station-context"]
        payload = {
            "status": "ok",
            "results": [
                supervisor.restart_service(
                    service_id,
                    include_dependencies=not args.no_dependencies,
                    reason="manual-restart",
                )
                for service_id in services
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "repair":
        services = args.services or ["ai-station-context"]
        payload = {
            "status": "ok",
            "results": [
                supervisor.repair_service(
                    service_id,
                    include_dependencies=not args.no_dependencies,
                    reason="manual-repair",
                )
                for service_id in services
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    supervisor_pid_file = (
        Path(args.pid_file) if args.pid_file else get_context_supervisor_pid_file()
    )
    supervisor_pid_file.parent.mkdir(parents=True, exist_ok=True)
    supervisor_pid_file.write_text(str(os.getpid()), encoding="utf-8")
    supervisor._write_log(
        f"Station supervisor started with interpreter {sys.executable}."
    )
    try:
        payload = supervisor.watch(
            service_ids=args.services,
            poll_seconds=args.poll_seconds,
            include_dependencies=not args.no_dependencies,
            boot_all=args.boot_all,
            once=args.once,
        )
        if args.once:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
    finally:
        supervisor_pid_file.unlink(missing_ok=True)
        supervisor._write_log("Station supervisor stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
