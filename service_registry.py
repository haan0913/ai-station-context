from __future__ import annotations

from collections import defaultdict
from typing import Any

from context_config import load_context_json


def load_service_registry() -> dict[str, Any]:
    return load_context_json("services.json")


def detect_port_conflicts(registry: dict[str, Any]) -> list[dict[str, Any]]:
    owners_by_port: dict[int, list[str]] = defaultdict(list)
    for name, port in registry.get("ports", {}).items():
        if isinstance(port, int):
            owners_by_port[port].append(name)

    conflicts: list[dict[str, Any]] = []
    for port, owners in sorted(owners_by_port.items()):
        if len(owners) > 1:
            conflicts.append({"port": port, "owners": owners})
    return conflicts


def build_service_snapshot() -> dict[str, Any]:
    registry = load_service_registry()
    return {
        "service_snapshot_version": registry.get("service_snapshot_version", "unknown"),
        "ports": registry.get("ports", {}),
        "services": registry.get("services", {}),
        "port_conflicts": detect_port_conflicts(registry),
    }
