from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from context_config import CONTEXT_CACHE_DIR, ensure_context_dirs  # noqa: E402
from context_service import ContextService  # noqa: E402
from operations import get_context_python, wait_for_context_http  # noqa: E402
from skill_router_advisory import format_skill_router_advisory_summary  # noqa: E402
from task_binding import (  # noqa: E402
    DEFAULT_TASKS_JSON,
    build_next_task_brief as _build_next_task_brief_impl,
    default_task_id as _default_task_id_impl,
    load_task as _load_task_impl,
    normalize_task_id as _normalize_task_id_impl,
)



def _default_task_id() -> int | None:
    """Fall back to the id stored in `.ai_station/active_task.txt` if it exists."""

    return _default_task_id_impl()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Ensure AI_STATION context package is ready for agent startup.")
    parser.add_argument("--hook-context", default="agent-session")
    parser.add_argument("--agent-id", default="unknown")
    parser.add_argument("--session-mode", default="interactive", choices=("interactive", "automation"))
    parser.add_argument("--profile", default="base")
    parser.add_argument("--include-mcp-http", action="store_true")
    parser.add_argument("--fail-on-drift", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument(
        "--next-task-brief",
        action="store_true",
        help="Emit a compact Task Master next-task payload instead of the full context package.",
    )
    parser.add_argument(
        "--max-task-text-chars",
        type=int,
        default=700,
        help="Maximum characters per task text field in --next-task-brief output.",
    )
    parser.add_argument(
        "--omit-task-policy",
        action="store_true",
        help="Omit metadata.atlas_policy from --next-task-brief output for discovery-only calls.",
    )
    parser.add_argument(
        "--include-full-task",
        action="store_true",
        help="Include the full bound Task Master task in the context package. Default is compact task metadata only.",
    )
    # Atlas pilot: bind an active Task Master task into the package so hooks
    # and wrappers can read scope + diagnosis policy from the single runtime
    # truth (the compiled context package).
    parser.add_argument("--task-id", type=int, default=None,
                        help="Task Master task id to bind into the package.")
    parser.add_argument("--task-tag", default="master",
                        help="Task Master tag (default: master).")
    parser.add_argument("--tasks-json", default=str(DEFAULT_TASKS_JSON),
                        help="Path to tasks.json (default: .taskmaster/tasks/tasks.json).")
    return parser


def _normalize_task_id(value: object) -> int | None:
    """Return a numeric Task Master id for ints or integer-like strings."""

    return _normalize_task_id_impl(value)


def load_task(tasks_json: Path, tag: str, task_id: int) -> dict | None:
    """Return the task dict for `task_id` under `tag`, or None if not found."""

    return _load_task_impl(tasks_json=tasks_json, tag=tag, task_id=task_id)


def build_next_task_brief(
    tasks_json: Path,
    tag: str,
    task_id: int | None,
    *,
    max_text_chars: int = 700,
    include_policy: bool = True,
) -> dict:
    """Return the low-token Task Master startup brief used by --next-task-brief."""

    return _build_next_task_brief_impl(
        tasks_json=tasks_json,
        tag=tag,
        task_id=task_id,
        max_text_chars=max_text_chars,
        include_policy=include_policy,
    )


def ensure_mcp_http_ready() -> dict[str, str]:
    start_script = PROJECT_ROOT / "scripts" / "start_mcp_server.ps1"
    stop_script = PROJECT_ROOT / "scripts" / "stop_mcp_server.ps1"
    supervisor_script = PROJECT_ROOT / "scripts" / "context_supervisor.py"

    completed = subprocess.run(
        [
            "powershell.exe",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(start_script),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise RuntimeError(detail or "ai-station-context HTTP startup failed.")
    payload = json.loads((completed.stdout or "{}").strip())
    wait_result = wait_for_context_http(require_ready=True, timeout_seconds=60)
    if wait_result.get("status") == "ok":
        merged = {str(key): str(value) for key, value in payload.items()}
        merged["wait_status"] = str(wait_result.get("status"))
        return merged
    if str(payload.get("status")) == "deferred":
        deferred_reason = str(payload.get("reason"))
        if deferred_reason == "session-start-active":
            raise RuntimeError(
                "ai-station-context HTTP startup deferred because canonical AI_STATION session-start is active; "
                "not stopping or falling back to supervisor while the canonical launch path owns startup."
            )
        if deferred_reason == "windows-service-restart-required":
            raise RuntimeError(
                "ai-station-context HTTP startup deferred because the Windows service requires an elevated restart; "
                "not stopping or falling back to supervisor while the Windows service is still running."
            )

    subprocess.run(
        [
            "powershell.exe",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(stop_script),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    fallback = subprocess.run(
        [
            str(get_context_python()),
            str(supervisor_script),
            "start",
            "--service",
            "ai-station-context",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if fallback.returncode != 0:
        detail = (fallback.stderr or fallback.stdout or "").strip()
        raise RuntimeError(
            "ai-station-context HTTP endpoint failed readiness wait "
            f"({wait_result}); supervisor fallback also failed: {detail or 'unknown error'}"
        )
    fallback_wait = wait_for_context_http(require_ready=True, timeout_seconds=60)
    if fallback_wait.get("status") != "ok":
        raise RuntimeError(
            "ai-station-context HTTP endpoint failed readiness wait "
            f"({wait_result}); supervisor fallback did not stabilize: {fallback_wait}"
        )
    fallback_payload = json.loads((fallback.stdout or "{}").strip() or "{}")
    merged = {str(key): str(value) for key, value in payload.items()}
    merged["wait_status"] = str(fallback_wait.get("status"))
    merged["fallback_mode"] = "supervisor-start"
    merged["fallback_reason"] = str(
        wait_result.get("ready_validation_error") or wait_result.get("status") or "readiness-timeout"
    )
    merged["fallback_status"] = str(fallback_payload.get("status", "ok"))
    return merged


def main() -> int:
    args = build_parser().parse_args()
    ensure_context_dirs()
    effective_task_id = args.task_id if args.task_id is not None else _default_task_id()
    if args.next_task_brief:
        brief = build_next_task_brief(
            Path(args.tasks_json),
            args.task_tag,
            effective_task_id,
            max_text_chars=args.max_task_text_chars,
            include_policy=not args.omit_task_policy,
        )
        cache_path = CONTEXT_CACHE_DIR / f"next_task_brief.{args.agent_id}.{args.session_mode}.json"
        cache_path.write_text(json.dumps(brief, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if not args.quiet:
            print(json.dumps(brief, ensure_ascii=False, separators=(",", ":")))
        return 0

    service = ContextService()
    package = service.build_context_package(
        agent_id=args.agent_id,
        session_mode=args.session_mode,
        profile=args.profile,
        task_id=effective_task_id,
        task_tag=args.task_tag,
        tasks_json=Path(args.tasks_json),
        include_full_task=args.include_full_task,
    )
    plan_alignment = package.get("plan_alignment", {})
    plan_status = str(plan_alignment.get("status", "unknown"))
    if plan_status == "failed":
        raise RuntimeError("Canonical context plan validation failed. Fix hard drift before starting agent work.")
    if args.fail_on_drift and plan_status == "drift":
        raise RuntimeError("Canonical context plan is drifting. Resolve drift before starting agent work.")

    task_bound = package.get("task") if isinstance(package.get("task"), dict) else None
    if effective_task_id is not None and task_bound is None and not args.quiet:
        print(
            f"[AI_STATION context:{args.hook_context}] "
            f"WARNING: task id {effective_task_id} not found in "
            f"{args.tasks_json} (tag={args.task_tag}). "
            f"Proceeding without active task binding.",
            file=sys.stderr,
        )

    cache_path = CONTEXT_CACHE_DIR / f"context_package.{args.agent_id}.{args.session_mode}.json"
    cache_path.write_text(json.dumps(package, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    http_status: dict[str, str] | None = None
    if args.include_mcp_http:
        http_status = ensure_mcp_http_ready()

    if not args.quiet:
        dataset_states = package["datasets"]["datasets"]
        dataset_summary = ", ".join(
            f"{item['dataset_id']}={item.get('status', {}).get('status', 'unknown')}" for item in dataset_states
        )
        service_version = package.get("service_snapshot_version", "unknown")
        policy_version = package.get("policy_version", "unknown")
        manifest_version = package.get("manifest_version", "unknown")
        runtime = package.get("readiness", {}).get("runtime", {})
        route_hint = "mem0-memory -> filemind-main -> bookmark-library"
        parts = [
            f"[AI_STATION context:{args.hook_context}]",
            f"Context package ready at {cache_path}.",
            f"manifest={manifest_version}.",
            f"policy={policy_version}.",
            f"services={service_version}.",
            f"plan={plan_status}.",
            f"profile={args.profile}.",
            f"mode={args.session_mode}.",
            f"datasets: {dataset_summary}.",
            f"runtime={runtime.get('selected_source', 'unknown')}.",
            f"Priority: {route_hint}.",
        ]
        if http_status and http_status.get("mcp_url"):
            parts.append(f"MCP loopback endpoint: {http_status['mcp_url']}.")
        if task_bound is not None:
            parts.append(
                f"task={task_bound.get('id')}:{(task_bound.get('title') or '')[:60]}."
            )
        skill_router_summary = format_skill_router_advisory_summary(package.get("skill_router_advisory"))
        if skill_router_summary:
            parts.append(skill_router_summary)
        if plan_alignment.get("next_actions"):
            parts.append(f"Next: {'; '.join(plan_alignment['next_actions'])}.")
        print(" ".join(parts))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
