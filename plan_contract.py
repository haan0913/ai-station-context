from __future__ import annotations

from pathlib import Path
from typing import Any

from context_config import load_context_json, resolve_bookmark_db_path, resolve_bookmark_qdrant_path
from runtime import get_runtime_status


def load_plan_contract() -> dict[str, Any]:
    return load_context_json("plan_contract.json")


def _add_check(
    checks: list[dict[str, Any]],
    *,
    name: str,
    passed: bool,
    detail: str,
    severity: str = "hard",
    expected: Any | None = None,
    actual: Any | None = None,
) -> None:
    checks.append(
        {
            "name": name,
            "status": "pass" if passed else ("warning" if severity == "soft" else "fail"),
            "severity": severity,
            "detail": detail,
            "expected": expected,
            "actual": actual,
        }
    )


def _dataset_map() -> dict[str, dict[str, Any]]:
    datasets = load_context_json("datasets.json").get("datasets", [])
    return {str(item.get("dataset_id")): dict(item) for item in datasets}


def _service_map() -> dict[str, dict[str, Any]]:
    return load_context_json("services.json").get("services", {})


def _profile_map() -> dict[str, dict[str, Any]]:
    return load_context_json("profiles.json").get("profiles", {})


def _operations_config() -> dict[str, Any]:
    return load_context_json("operations.json").get("ai_station_context", {})


def _status_counts(checks: list[dict[str, Any]]) -> dict[str, int]:
    failures = sum(1 for item in checks if item["status"] == "fail")
    warnings = sum(1 for item in checks if item["status"] == "warning")
    passes = sum(1 for item in checks if item["status"] == "pass")
    return {"passes": passes, "warnings": warnings, "failures": failures}


def validate_plan_alignment(package: dict[str, Any]) -> dict[str, Any]:
    contract = load_plan_contract()
    services = _service_map()
    profiles = _profile_map()
    datasets = _dataset_map()
    operations = _operations_config()
    readiness = package.get("readiness", {})
    runtime_status = readiness.get("runtime") or get_runtime_status()
    checks: list[dict[str, Any]] = []

    required_services = contract.get("required_services", {})
    for service_name, expectations in required_services.items():
        service = services.get(service_name)
        _add_check(
            checks,
            name=f"service:{service_name}:registered",
            passed=service is not None,
            detail=f"{service_name} must exist in the shared service registry.",
            expected="registered",
            actual="registered" if service is not None else "missing",
        )
        if service is None:
            continue
        for field in ("transport", "profile", "url", "mcp_url"):
            if field not in expectations:
                continue
            _add_check(
                checks,
                name=f"service:{service_name}:{field}",
                passed=service.get(field) == expectations[field],
                detail=f"{service_name} must keep the expected {field}.",
                expected=expectations[field],
                actual=service.get(field),
            )

    required_profiles = contract.get("required_profiles", {})
    for profile_name, expected_servers in required_profiles.items():
        profile = profiles.get(profile_name, {})
        actual_servers = list(profile.get("mcp_servers", []))
        _add_check(
            checks,
            name=f"profile:{profile_name}:servers",
            passed=actual_servers == expected_servers,
            detail=f"{profile_name} profile MCP server order must stay canonical.",
            expected=expected_servers,
            actual=actual_servers,
        )

    required_datasets = contract.get("required_datasets", {})
    for dataset_id, expectations in required_datasets.items():
        dataset = datasets.get(dataset_id)
        _add_check(
            checks,
            name=f"dataset:{dataset_id}:registered",
            passed=dataset is not None,
            detail=f"{dataset_id} must be present in the canonical dataset manifest.",
            expected="registered",
            actual="registered" if dataset is not None else "missing",
        )
        if dataset is None:
            continue
        for field in ("domain", "source_kind"):
            _add_check(
                checks,
                name=f"dataset:{dataset_id}:{field}",
                passed=dataset.get(field) == expectations[field],
                detail=f"{dataset_id} must keep the expected {field}.",
                expected=expectations[field],
                actual=dataset.get(field),
            )

    base_profile = profiles.get("base", {})
    excluded_services = contract.get("separation_rules", {}).get("base_profile_excludes", [])
    for service_name in excluded_services:
        _add_check(
            checks,
            name=f"profile:base:excludes:{service_name}",
            passed=service_name not in list(base_profile.get("mcp_servers", [])),
            detail=f"Base profile must not automatically attach {service_name}.",
            expected="not present",
            actual="present" if service_name in list(base_profile.get("mcp_servers", [])) else "not present",
        )

    semantic_front_door = contract.get("separation_rules", {}).get("semantic_front_door_service")
    memory_authority = contract.get("separation_rules", {}).get("memory_authority_service")
    _add_check(
        checks,
        name="separation:semantic-vs-memory",
        passed=bool(semantic_front_door and memory_authority and semantic_front_door != memory_authority),
        detail="Semantic retrieval and durable memory must remain separate MCP surfaces.",
        expected="distinct services",
        actual=[semantic_front_door, memory_authority],
    )

    package_profile = str(package.get("profile", "base"))
    package_servers = list(package.get("active_mcp_servers", []))
    expected_package_servers = required_profiles.get(package_profile)
    if expected_package_servers is not None:
        _add_check(
            checks,
            name=f"package:{package_profile}:active-mcp",
            passed=package_servers == expected_package_servers,
            detail=f"Context package for profile {package_profile} must expose the canonical MCP stack.",
            expected=expected_package_servers,
            actual=package_servers,
        )

    port_conflicts = readiness.get("service_snapshot", {}).get("port_conflicts", [])
    _add_check(
        checks,
        name="registry:port-conflicts",
        passed=not port_conflicts,
        detail="Service registry must remain free of port conflicts.",
        expected=[],
        actual=port_conflicts,
    )

    filemind_api_port = load_context_json("services.json").get("ports", {}).get("filemind_api_http")
    blocked_port = contract.get("storage_rules", {}).get("filemind_api_must_not_use_port")
    _add_check(
        checks,
        name="filemind-api:port",
        passed=filemind_api_port != blocked_port,
        detail="FileMind standalone API must stay off the XMCP 8000 port.",
        expected=f"not {blocked_port}",
        actual=filemind_api_port,
    )

    bookmark_db_path = resolve_bookmark_db_path()
    bookmark_qdrant_path = resolve_bookmark_qdrant_path()
    bookmark_db_root = Path(str(contract.get("storage_rules", {}).get("bookmark_db_root", "")))
    bookmark_qdrant_root = Path(str(contract.get("storage_rules", {}).get("bookmark_qdrant_root", "")))
    _add_check(
        checks,
        name="bookmarks:db-root",
        passed=bookmark_db_root in bookmark_db_path.parents or bookmark_db_path == bookmark_db_root,
        detail="Bookmark SQLite storage must live under the canonical AI_STATION data root.",
        expected=str(bookmark_db_root),
        actual=str(bookmark_db_path),
    )
    _add_check(
        checks,
        name="bookmarks:qdrant-root",
        passed=bookmark_qdrant_root in bookmark_qdrant_path.parents or bookmark_qdrant_path == bookmark_qdrant_root,
        detail="Bookmark Qdrant storage must live under the canonical AI_STATION data root.",
        expected=str(bookmark_qdrant_root),
        actual=str(bookmark_qdrant_path),
    )

    preferred_python = str(contract.get("runtime_rules", {}).get("preferred_python_major_minor", "3.12"))
    _add_check(
        checks,
        name="runtime:preferred-python",
        passed=runtime_status.get("selected_major_minor") == preferred_python,
        severity="soft",
        detail="semantic-core should prefer the pinned Python baseline.",
        expected=preferred_python,
        actual=runtime_status.get("selected_major_minor"),
    )
    _add_check(
        checks,
        name="runtime:dedicated-runtime-ready",
        passed=bool(runtime_status.get("dedicated_runtime_ready")),
        severity="soft",
        detail="semantic-core should run from the dedicated managed runtime instead of the fallback bridge.",
        expected=True,
        actual=runtime_status.get("dedicated_runtime_ready"),
    )
    _add_check(
        checks,
        name="runtime:uv-lock-present",
        passed=bool(runtime_status.get("lockfiles", {}).get("uv_lock_exists")),
        severity="soft",
        detail="uv lockfile should exist once the bridge from requirements.lock.txt is retired.",
        expected=True,
        actual=runtime_status.get("lockfiles", {}).get("uv_lock_exists"),
    )

    filemind_status = readiness.get("filemind-main", {})
    bookmark_status = readiness.get("bookmark-library", {})
    shared_qdrant_url = str(contract.get("storage_rules", {}).get("shared_qdrant_url", ""))
    _add_check(
        checks,
        name="qdrant:filemind-shared",
        passed=filemind_status.get("qdrant_mode") == "http" and filemind_status.get("qdrant_url") == shared_qdrant_url,
        severity="soft",
        detail="FileMind should move from local Qdrant to the shared Qdrant service.",
        expected={"qdrant_mode": "http", "qdrant_url": shared_qdrant_url},
        actual={"qdrant_mode": filemind_status.get("qdrant_mode"), "qdrant_url": filemind_status.get("qdrant_url")},
    )
    _add_check(
        checks,
        name="qdrant:bookmark-shared",
        passed=bookmark_status.get("qdrant_target") == shared_qdrant_url,
        severity="soft",
        detail="Bookmark semantic retrieval should move from local Qdrant to the shared Qdrant service.",
        expected=shared_qdrant_url,
        actual=bookmark_status.get("qdrant_target"),
    )

    ai_station_context_service = services.get("ai-station-context", {})
    _add_check(
        checks,
        name="service:ai-station-context:health-url",
        passed=bool(ai_station_context_service.get("health_url")),
        severity="soft",
        detail="ai-station-context should expose a dedicated health endpoint for health-first startup.",
        expected="configured",
        actual=ai_station_context_service.get("health_url"),
    )
    expected_service_name = str(contract.get("operations_rules", {}).get("windows_service_name", ""))
    configured_service_name = str(ai_station_context_service.get("service_name") or operations.get("windows_service", {}).get("service_name") or "")
    _add_check(
        checks,
        name="service:ai-station-context:windows-service-name",
        passed=bool(expected_service_name and configured_service_name == expected_service_name),
        severity="soft",
        detail="ai-station-context should keep the canonical Windows service identity for supervised startup.",
        expected=expected_service_name,
        actual=configured_service_name,
    )
    backup_root = Path(str(contract.get("operations_rules", {}).get("backup_root", "")))
    configured_backup_root = Path(str(operations.get("backup", {}).get("backup_root", "")))
    _add_check(
        checks,
        name="operations:backup-root",
        passed=bool(configured_backup_root and configured_backup_root == backup_root and configured_backup_root.exists()),
        severity="soft",
        detail="Context backups should write to the canonical shared backup root.",
        expected=str(backup_root),
        actual=str(configured_backup_root),
    )
    expected_backup_collections = list(contract.get("operations_rules", {}).get("required_backup_collections", []))
    actual_backup_collections = list(operations.get("backup", {}).get("collections", []))
    _add_check(
        checks,
        name="operations:backup-collections",
        passed=actual_backup_collections == expected_backup_collections,
        severity="soft",
        detail="Context backups should cover the canonical shared Qdrant collections.",
        expected=expected_backup_collections,
        actual=actual_backup_collections,
    )

    counts = _status_counts(checks)
    status = "ok"
    if counts["failures"]:
        status = "failed"
    elif counts["warnings"]:
        status = "drift"

    next_actions: list[str] = []
    if any(item["name"] == "runtime:dedicated-runtime-ready" and item["status"] == "warning" for item in checks):
        next_actions.append("Provision the semantic-core Python 3.12 runtime and retire the fallback bridge.")
    if any(item["name"] == "runtime:uv-lock-present" and item["status"] == "warning" for item in checks):
        next_actions.append("Generate and check in uv.lock after the dedicated runtime is provisioned.")
    if any(item["name"].startswith("qdrant:") and item["status"] == "warning" for item in checks):
        next_actions.append("Migrate FileMind and bookmark collections onto the shared Qdrant service, then enable shared mode.")
    if any(item["name"].startswith("service:ai-station-context:windows-service") and item["status"] == "warning" for item in checks):
        next_actions.append("Register the ai-station-context Windows service so supervised startup becomes the default control path.")
    if any(item["name"].startswith("operations:backup") and item["status"] == "warning" for item in checks):
        next_actions.append("Configure the canonical backup root and shared-Qdrant collection list for context backups.")

    return {
        "contract_version": contract.get("contract_version", "unknown"),
        "goal": contract.get("goal", ""),
        "status": status,
        "summary": counts,
        "checks": checks,
        "next_actions": next_actions,
    }
