from __future__ import annotations

import argparse
import json
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
AI_STATION_ROOT = Path("C:/AI_STATION")
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(AI_STATION_ROOT / "hub" / "scripts") not in sys.path:
    sys.path.insert(0, str(AI_STATION_ROOT / "hub" / "scripts"))

from context_service import ContextService  # noqa: E402
from cross_agent_instruction_sync import validate_instruction_sync  # noqa: E402
from filemind_adapter import warm_runtime as warm_filemind_runtime  # noqa: E402
from operations import get_smoke_settings, validate_operator_mode_contract  # noqa: E402


@dataclass(frozen=True)
class AcceptanceTarget:
    name: str
    path: Path
    format: str
    required_services: tuple[str, ...] = ("ai-station-context", "mem0-memory")
    required_markers: tuple[str, ...] = ()


TARGETS = [
    AcceptanceTarget("workspace-mcp", AI_STATION_ROOT / ".mcp.json", "json"),
    AcceptanceTarget(
        "claude",
        AI_STATION_ROOT / "hub" / "agents" / "assistants" / ".claude" / "settings.json",
        "json",
        required_services=(),
        required_markers=(
            "ensure_context_ready.py",
            "--agent-id claude",
            "--profile base",
        ),
    ),
    AcceptanceTarget(
        "codex",
        AI_STATION_ROOT / "hub" / "agents" / "assistants" / ".codex" / "config.toml",
        "toml",
    ),
    AcceptanceTarget(
        "gemini",
        AI_STATION_ROOT / "hub" / "agents" / "assistants" / ".gemini" / "settings.json",
        "json",
    ),
    AcceptanceTarget(
        "qwen",
        AI_STATION_ROOT / "hub" / "agents" / "assistants" / ".qwen" / "settings.json",
        "json",
    ),
    AcceptanceTarget(
        "openclaw",
        AI_STATION_ROOT
        / "hub"
        / "agents"
        / "assistants"
        / ".openclaw"
        / "openclaw.json",
        "json",
    ),
    AcceptanceTarget(
        "kimi",
        AI_STATION_ROOT / "hub" / "agents" / "assistants" / ".kimi" / "config.toml",
        "toml",
    ),
    AcceptanceTarget(
        "antigravity",
        AI_STATION_ROOT
        / "hub"
        / "agents"
        / "assistants"
        / ".gemini"
        / "antigravity"
        / "mcp_config.json",
        "json",
    ),
]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate cross-agent rollout for the canonical AI_STATION context layer."
    )
    parser.add_argument("--profile", default="base")
    parser.add_argument(
        "--session-mode", default="interactive", choices=("interactive", "automation")
    )
    return parser


def _load_payload(target: AcceptanceTarget) -> Any:
    if target.format == "json":
        return json.loads(target.path.read_text(encoding="utf-8"))
    if target.format == "toml":
        return tomllib.loads(target.path.read_text(encoding="utf-8"))
    return target.path.read_text(encoding="utf-8")


def _contains_service_name(payload: Any, service_name: str) -> bool:
    if isinstance(payload, dict):
        if service_name in payload:
            return True
        return any(
            _contains_service_name(value, service_name) for value in payload.values()
        )
    if isinstance(payload, list):
        return any(_contains_service_name(item, service_name) for item in payload)
    if isinstance(payload, str):
        return service_name in payload
    return False


def validate_target(target: AcceptanceTarget) -> dict[str, Any]:
    payload: Any = None
    problems: list[str] = []
    if not target.path.exists():
        problems.append(f"Config file missing: {target.path}")
    else:
        try:
            payload = _load_payload(target)
        except Exception as exc:
            problems.append(f"Failed to parse {target.path}: {exc}")

    found_services: dict[str, bool] = {}
    if payload is not None:
        for service_name in target.required_services:
            found_services[service_name] = _contains_service_name(payload, service_name)
            if not found_services[service_name]:
                problems.append(f"{service_name} was not found in {target.path}")
    else:
        for service_name in target.required_services:
            found_services[service_name] = False

    serialized = (
        json.dumps(payload, ensure_ascii=False)
        if payload is not None and not isinstance(payload, str)
        else str(payload or "")
    )
    found_markers: dict[str, bool] = {}
    for marker in target.required_markers:
        found_markers[marker] = marker in serialized
        if not found_markers[marker]:
            problems.append(f"Marker `{marker}` was not found in {target.path}")

    return {
        "name": target.name,
        "path": str(target.path),
        "status": "ok" if not problems else "failed",
        "required_services": list(target.required_services),
        "found_services": found_services,
        "required_markers": list(target.required_markers),
        "found_markers": found_markers,
        "problems": problems,
    }


def _build_package(
    service: ContextService, agent_id: str, *, profile: str, session_mode: str
) -> dict[str, Any]:
    package = service.build_context_package(
        agent_id=agent_id, profile=profile, session_mode=session_mode
    )
    return {
        "agent_id": agent_id,
        "manifest_version": package.get("manifest_version"),
        "policy_version": package.get("policy_version"),
        "service_snapshot_version": package.get("service_snapshot_version"),
        "active_mcp_servers": package.get("active_mcp_servers", []),
        "plan_status": package.get("plan_alignment", {}).get("status"),
    }


def _package_consistency(packages: list[dict[str, Any]]) -> dict[str, Any]:
    baseline = packages[0]
    mismatches: list[dict[str, Any]] = []
    for item in packages[1:]:
        for key in (
            "manifest_version",
            "policy_version",
            "service_snapshot_version",
            "active_mcp_servers",
            "plan_status",
        ):
            if item.get(key) != baseline.get(key):
                mismatches.append(
                    {
                        "agent_id": item.get("agent_id"),
                        "field": key,
                        "expected": baseline.get(key),
                        "actual": item.get(key),
                    }
                )
    return {
        "status": "ok" if not mismatches else "failed",
        "baseline": baseline,
        "mismatches": mismatches,
    }


def _check_memory_recall(payload: dict[str, Any]) -> dict[str, Any]:
    problems: list[str] = []
    if payload.get("status") != "ok":
        problems.append(f"Memory recall returned status={payload.get('status')}.")
    if payload.get("warnings"):
        problems.extend(
            f"Memory recall warning: {warning}"
            for warning in payload.get("warnings", [])
        )
    if "mem0-memory" not in payload.get("used_datasets", []):
        problems.append("Memory recall did not use mem0-memory.")
    return {
        "status": "ok" if not problems else "failed",
        "used_datasets": payload.get("used_datasets", []),
        "warning_count": len(payload.get("warnings", [])),
        "problems": problems,
        "payload": payload,
    }


def _check_dataset_search(
    payload: dict[str, Any], *, label: str, expected_dataset: str
) -> dict[str, Any]:
    problems: list[str] = []
    if payload.get("status") != "ok":
        problems.append(f"{label} search returned status={payload.get('status')}.")
    if expected_dataset not in payload.get("used_datasets", []):
        problems.append(f"{label} search did not use {expected_dataset}.")
    if payload.get("warnings"):
        problems.extend(
            f"{label} warning: {warning}" for warning in payload.get("warnings", [])
        )
    return {
        "status": "ok" if not problems else "failed",
        "expected_dataset": expected_dataset,
        "used_datasets": payload.get("used_datasets", []),
        "warning_count": len(payload.get("warnings", [])),
        "problems": problems,
        "payload": payload,
    }


def _check_service_registry_alignment(readiness: dict[str, Any]) -> dict[str, Any]:
    required_services = (
        "ai-station-context",
        "mem0-memory",
        "filemind-api",
        "qdrant-shared",
    )
    services = readiness.get("service_snapshot", {}).get("services", {})
    dependency_statuses = readiness.get("dependency_statuses", {})
    problems: list[str] = []
    for service_name in required_services:
        if service_name not in services:
            problems.append(f"Service registry is missing {service_name}.")
    for service_name in ("qdrant-shared", "filemind-api"):
        live_status = str(
            dependency_statuses.get(service_name, {}).get("status", "unknown")
        )
        if live_status != "ok":
            problems.append(f"{service_name} live dependency status is {live_status}.")
    return {
        "status": "ok" if not problems else "failed",
        "required_services": list(required_services),
        "registered_services": sorted(str(name) for name in services.keys()),
        "dependency_statuses": {
            name: str(status.get("status", "unknown"))
            for name, status in dependency_statuses.items()
        },
        "problems": problems,
    }


def run_acceptance(*, profile: str, session_mode: str) -> dict[str, Any]:
    prewarm = warm_filemind_runtime(block=True)
    config_results = [validate_target(target) for target in TARGETS]
    instruction_sync = validate_instruction_sync()
    service = ContextService()
    smoke_settings = get_smoke_settings()
    agent_ids = list(smoke_settings.get("agent_ids", []))
    memory_query = str(
        smoke_settings.get(
            "memory_query", "What did we decide about the canonical semantic layer?"
        )
    )
    workspace_query = str(
        smoke_settings.get("workspace_query", "ai station context runtime qdrant")
    )
    research_query = str(
        smoke_settings.get("research_query", "bookmark research summary thread")
    )
    packages = [
        _build_package(service, agent_id, profile=profile, session_mode=session_mode)
        for agent_id in agent_ids
    ]
    package_consistency = (
        _package_consistency(packages)
        if packages
        else {"status": "ok", "baseline": {}, "mismatches": []}
    )
    readiness = service.get_readiness()
    memory_recall = _check_memory_recall(
        service.recall_memory(memory_query, session_mode=session_mode, limit=3)
    )
    workspace_search = _check_dataset_search(
        service.semantic_search(
            workspace_query, intent="workspace", session_mode=session_mode, limit=3
        ),
        label="workspace",
        expected_dataset="filemind-main",
    )
    research_search = _check_dataset_search(
        service.semantic_search(
            research_query, intent="research", session_mode=session_mode, limit=3
        ),
        label="research",
        expected_dataset="bookmark-library",
    )
    service_registry = _check_service_registry_alignment(readiness)
    operator_mode_contract = validate_operator_mode_contract(
        readiness.get("operations", {}).get("status", {})
    )

    failures = [
        problem for result in config_results for problem in result.get("problems", [])
    ]
    failures.extend(instruction_sync.get("problems", []))
    if package_consistency.get("status") != "ok":
        failures.append(
            "Context package consistency failed across configured agent ids."
        )
    if readiness.get("status") != "ok":
        failures.append(
            f"Acceptance expected live readiness to be ok but saw {readiness.get('status')}."
        )
    failures.extend(operator_mode_contract.get("problems", []))
    if prewarm.get("status") != "ready":
        failures.append("Acceptance expected FileMind warmup to be ready.")
    failures.extend(memory_recall.get("problems", []))
    failures.extend(workspace_search.get("problems", []))
    failures.extend(research_search.get("problems", []))
    failures.extend(service_registry.get("problems", []))

    return {
        "status": "ok" if not failures else "failed",
        "profile": profile,
        "session_mode": session_mode,
        "prewarm": prewarm,
        "configs": config_results,
        "instruction_sync": instruction_sync,
        "packages": packages,
        "package_consistency": package_consistency,
        "readiness": readiness,
        "operator_mode_contract": operator_mode_contract,
        "service_registry": service_registry,
        "memory_recall": memory_recall,
        "workspace_search": workspace_search,
        "research_search": research_search,
        "failures": failures,
    }


def main() -> int:
    args = build_parser().parse_args()
    result = run_acceptance(profile=args.profile, session_mode=args.session_mode)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
