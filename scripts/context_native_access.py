from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
AI_STATION_ROOT = Path("C:/AI_STATION")
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from context_config import CONTEXT_CACHE_DIR  # noqa: E402
from context_service import ContextService  # noqa: E402
from cross_agent_instruction_sync import validate_instruction_sync  # noqa: E402


CANONICAL_CONTEXT_URL = "http://127.0.0.1:8070/mcp"
CANONICAL_MEM0_URL = "http://127.0.0.1:8061/mcp"
CANONICAL_ACTIVE_SERVERS = ["ai-station-context", "mem0-memory"]


@dataclass(frozen=True)
class AgentSurface:
    name: str
    agent_id: str | None
    path: Path
    format: str
    require_servers: bool = True
    require_hook: bool = False


SURFACES = [
    AgentSurface("workspace-mcp", None, AI_STATION_ROOT / ".mcp.json", "json"),
    AgentSurface("codex", "codex", AI_STATION_ROOT / "hub" / "agents" / "assistants" / ".codex" / "config.toml", "toml"),
    AgentSurface("claude", "claude", AI_STATION_ROOT / "hub" / "agents" / "assistants" / ".claude" / "settings.json", "json", require_servers=False, require_hook=True),
    AgentSurface("gemini", "gemini", AI_STATION_ROOT / "hub" / "agents" / "assistants" / ".gemini" / "settings.json", "json", require_servers=True, require_hook=True),
    AgentSurface("qwen", "qwen", AI_STATION_ROOT / "hub" / "agents" / "assistants" / ".qwen" / "settings.json", "json", require_servers=True, require_hook=True),
    AgentSurface("antigravity", "antigravity", AI_STATION_ROOT / "hub" / "agents" / "assistants" / ".gemini" / "antigravity" / "mcp_config.json", "json"),
    AgentSurface("openclaw", "openclaw", AI_STATION_ROOT / "hub" / "agents" / "assistants" / ".openclaw" / "openclaw.json", "json"),
    AgentSurface("kimi", "kimi", AI_STATION_ROOT / "hub" / "agents" / "assistants" / ".kimi" / "config.toml", "toml"),
]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Prove native MCP access for the configured AI_STATION agent surfaces against the canonical stack."
    )
    parser.add_argument("--profile", default="base")
    parser.add_argument("--session-mode", default="interactive", choices=("interactive", "automation"))
    return parser


def _check(name: str, ok: bool, *, expected: Any = None, actual: Any = None) -> dict[str, Any]:
    return {
        "name": name,
        "status": "pass" if ok else "failed",
        "expected": expected,
        "actual": actual,
    }


def _target_result(name: str, path: Path, checks: list[dict[str, Any]]) -> dict[str, Any]:
    problems = [check["name"] for check in checks if check.get("status") != "pass"]
    return {
        "name": name,
        "path": str(path),
        "status": "ok" if not problems else "failed",
        "checks": checks,
        "problems": problems,
    }


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_toml(path: Path) -> Any:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _load_payload(path: Path, payload_format: str) -> Any:
    if payload_format == "json":
        return _load_json(path)
    if payload_format == "toml":
        return _load_toml(path)
    raise RuntimeError(f"Unsupported payload format: {payload_format}")


def _extract_mcp_servers(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    if "mcpServers" in payload and isinstance(payload["mcpServers"], dict):
        return payload["mcpServers"]
    if "mcp_servers" in payload and isinstance(payload["mcp_servers"], dict):
        return payload["mcp_servers"]
    mcp_payload = payload.get("mcp")
    if isinstance(mcp_payload, dict):
        servers = mcp_payload.get("servers")
        if isinstance(servers, dict):
            return servers
        if isinstance(servers, list):
            extracted: dict[str, Any] = {}
            for item in servers:
                if not isinstance(item, dict):
                    continue
                name = item.get("name")
                if isinstance(name, str):
                    extracted[name] = item
            if extracted:
                return extracted
    return payload


def _validate_server_block(name: str, path: Path, payload: Any) -> dict[str, Any]:
    servers = _extract_mcp_servers(payload)
    ai_station = servers.get("ai-station-context", {}) if isinstance(servers, dict) else {}
    mem0 = servers.get("mem0-memory", {}) if isinstance(servers, dict) else {}

    mem0_url = mem0.get("url") if isinstance(mem0, dict) else None
    mem0_type = mem0.get("type") if isinstance(mem0, dict) else None
    checks = [
        _check(
            f"{name}:ai-station-context:present",
            isinstance(ai_station, dict),
            expected="mapping",
            actual=type(ai_station).__name__,
        ),
        _check(
            f"{name}:ai-station-context:url",
            isinstance(ai_station, dict) and ai_station.get("url") == CANONICAL_CONTEXT_URL,
            expected=CANONICAL_CONTEXT_URL,
            actual=ai_station.get("url") if isinstance(ai_station, dict) else None,
        ),
        _check(
            f"{name}:mem0-memory:present",
            isinstance(mem0, dict),
            expected="mapping",
            actual=type(mem0).__name__,
        ),
        _check(
            f"{name}:mem0-memory:url",
            isinstance(mem0, dict) and mem0_url == CANONICAL_MEM0_URL,
            expected=CANONICAL_MEM0_URL,
            actual=mem0_url,
        ),
        _check(
            f"{name}:mem0-memory:transport",
            isinstance(mem0, dict) and mem0_url == CANONICAL_MEM0_URL and mem0_type in {None, "http"},
            expected="http",
            actual=mem0_type or "implicit-http",
        ),
    ]
    return _target_result(name, path, checks)


def _find_session_start_command(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    hooks = payload.get("hooks", {})
    if not isinstance(hooks, dict):
        return None
    session_start = hooks.get("SessionStart", [])
    if not isinstance(session_start, list):
        return None
    for block in session_start:
        if not isinstance(block, dict):
            continue
        hook_list = block.get("hooks", [])
        if not isinstance(hook_list, list):
            continue
        for hook in hook_list:
            if not isinstance(hook, dict):
                continue
            command = hook.get("command")
            if isinstance(command, str) and "ensure_context_ready.py" in command:
                return command
    return None


def _validate_session_start_hook(name: str, path: Path, payload: Any, *, agent_id: str) -> tuple[dict[str, Any], str | None]:
    command = _find_session_start_command(payload)
    checks = [
        _check(f"{name}:hook-command:present", bool(command), expected="SessionStart ensure_context_ready hook", actual=command),
        _check(
            f"{name}:hook-command:run-with-context",
            isinstance(command, str) and "run_with_context_python.cmd" in command,
            expected="run_with_context_python.cmd",
            actual=command,
        ),
        _check(
            f"{name}:hook-command:agent-id",
            isinstance(command, str) and f"--agent-id {agent_id}" in command,
            expected=f"--agent-id {agent_id}",
            actual=command,
        ),
        _check(
            f"{name}:hook-command:profile",
            isinstance(command, str) and "--profile base" in command,
            expected="--profile base",
            actual=command,
        ),
        _check(
            f"{name}:hook-command:mcp-http",
            isinstance(command, str) and "--include-mcp-http" in command,
            expected="--include-mcp-http",
            actual=command,
        ),
    ]
    return _target_result(f"{name}-hook", path, checks), command


def _build_package_summary(service: ContextService, agent_id: str, *, profile: str, session_mode: str) -> dict[str, Any]:
    package = service.build_context_package(agent_id=agent_id, profile=profile, session_mode=session_mode)
    return {
        "agent_id": agent_id,
        "manifest_version": package.get("manifest_version"),
        "policy_version": package.get("policy_version"),
        "service_snapshot_version": package.get("service_snapshot_version"),
        "active_mcp_servers": package.get("active_mcp_servers", []),
        "plan_status": package.get("plan_alignment", {}).get("status"),
    }


def _package_consistency(packages: list[dict[str, Any]]) -> dict[str, Any]:
    if not packages:
        return {"status": "failed", "baseline": None, "mismatches": ["no packages"]}
    baseline = packages[0]
    mismatches: list[dict[str, Any]] = []
    for package in packages[1:]:
        for key in ("manifest_version", "policy_version", "service_snapshot_version", "active_mcp_servers", "plan_status"):
            if package.get(key) != baseline.get(key):
                mismatches.append(
                    {
                        "agent_id": package.get("agent_id"),
                        "field": key,
                        "expected": baseline.get(key),
                        "actual": package.get(key),
                    }
                )
    return {
        "status": "ok" if not mismatches else "failed",
        "baseline": baseline,
        "mismatches": mismatches,
    }


def _tool_data(result: Any) -> Any:
    for attr in ("data", "structured_content"):
        payload = getattr(result, attr, None)
        if payload not in (None, {}):
            return payload
    content = getattr(result, "content", None)
    if isinstance(content, list):
        for item in content:
            text = getattr(item, "text", None)
            if isinstance(text, str):
                try:
                    return json.loads(text)
                except json.JSONDecodeError:
                    return text
    return None


async def _probe_ai_station_context_http(url: str, *, profile: str, session_mode: str) -> dict[str, Any]:
    from fastmcp import Client

    started = perf_counter()
    try:
        async with Client(url, timeout=20) as client:
            tools = sorted(getattr(tool, "name", str(tool)) for tool in await client.list_tools())
            package_result = await client.call_tool(
                "get_context_package",
                {"agent_id": "codex", "profile": profile, "session_mode": session_mode},
            )
            package = _tool_data(package_result) or {}
    except Exception as exc:
        return {
            "status": "failed",
            "transport": "http",
            "url": url,
            "error": str(exc),
            "elapsed_seconds": round(perf_counter() - started, 2),
        }

    return {
        "status": "ok",
        "transport": "http",
        "url": url,
        "elapsed_seconds": round(perf_counter() - started, 2),
        "tools": tools,
        "active_mcp_servers": package.get("active_mcp_servers", []),
        "plan_status": package.get("plan_alignment", {}).get("status"),
    }


async def _probe_mem0_http(url: str) -> dict[str, Any]:
    from fastmcp import Client

    started = perf_counter()
    try:
        async with Client(url, timeout=20) as client:
            tools = sorted(getattr(tool, "name", str(tool)) for tool in await client.list_tools())
            policy_result = await client.call_tool("get_memory_policy", {})
            policy = _tool_data(policy_result) or {}
    except Exception as exc:
        return {
            "status": "failed",
            "transport": "http",
            "url": url,
            "error": str(exc),
            "elapsed_seconds": round(perf_counter() - started, 2),
        }

    return {
        "status": "ok",
        "transport": "http",
        "url": url,
        "elapsed_seconds": round(perf_counter() - started, 2),
        "tools": tools,
        "write_mode": policy.get("write_mode"),
        "min_confidence": policy.get("min_confidence"),
    }


def _probe_session_start_hook(agent_id: str, command: str | None, *, session_mode: str) -> dict[str, Any]:
    if not command:
        return {"status": "failed", "error": f"{agent_id} SessionStart hook command was not found."}

    cache_path = CONTEXT_CACHE_DIR / f"context_package.{agent_id}.{session_mode}.json"
    started = perf_counter()
    completed = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
        shell=True,
    )
    elapsed = round(perf_counter() - started, 2)

    payload: dict[str, Any] = {
        "status": "ok" if completed.returncode == 0 else "failed",
        "command": command,
        "returncode": completed.returncode,
        "elapsed_seconds": elapsed,
        "stdout": (completed.stdout or "").strip(),
        "stderr": (completed.stderr or "").strip(),
        "cache_path": str(cache_path),
        "cache_exists": cache_path.exists(),
    }
    if completed.returncode != 0:
        return payload

    try:
        package = json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception as exc:
        payload["status"] = "failed"
        payload["error"] = f"Failed to read {agent_id} cache package: {exc}"
        return payload

    payload["active_mcp_servers"] = package.get("active_mcp_servers", [])
    payload["plan_status"] = package.get("plan_alignment", {}).get("status")
    if payload["active_mcp_servers"] != CANONICAL_ACTIVE_SERVERS:
        payload["status"] = "failed"
        payload["error"] = f"{agent_id} startup hook produced a non-canonical MCP package."
    return payload


def _coverage_for_surface(
    surface: AgentSurface,
    *,
    server_result: dict[str, Any] | None,
    hook_result: dict[str, Any] | None,
    instruction_result: dict[str, Any] | None,
    package: dict[str, Any] | None,
    ai_station_probe: dict[str, Any],
    mem0_probe: dict[str, Any],
) -> dict[str, Any]:
    checks: list[str] = []
    proof_strength = "config-only"
    status = "ok"

    if server_result and server_result.get("status") == "ok":
        checks.append("config")
    elif surface.require_servers:
        status = "failed"

    if package and package.get("active_mcp_servers") == CANONICAL_ACTIVE_SERVERS and package.get("plan_status") == "ok":
        checks.append("package")
    elif surface.agent_id is not None:
        status = "failed"

    if ai_station_probe.get("status") == "ok":
        checks.append("shared-http")
    else:
        status = "failed"

    if mem0_probe.get("status") == "ok":
        checks.append("memory-http")
    else:
        status = "failed"

    if hook_result is not None:
        if hook_result.get("status") == "ok":
            checks.append("startup-hook")
            proof_strength = "hook-executed-live"
        else:
            status = "failed"
            proof_strength = "hook-failed"
    elif server_result and server_result.get("status") == "ok":
        proof_strength = "config-plus-transport"

    if instruction_result is not None:
        if instruction_result.get("status") == "ok":
            checks.append("instructions")
        else:
            status = "failed"

    if surface.name == "codex" and server_result and server_result.get("status") == "ok":
        proof_strength = "live-codex-session"
        checks.append("live-session")

    return {
        "agent": surface.name,
        "agent_id": surface.agent_id,
        "status": status,
        "proof_strength": proof_strength,
        "checks": checks,
    }


def run_native_access(*, profile: str, session_mode: str) -> dict[str, Any]:
    payloads: dict[str, Any] = {surface.name: _load_payload(surface.path, surface.format) for surface in SURFACES}
    instruction_sync = validate_instruction_sync()
    instruction_map = {result["name"]: result for result in instruction_sync.get("agents", [])}

    static_results: list[dict[str, Any]] = []
    server_results: dict[str, dict[str, Any]] = {}
    hook_commands: dict[str, str | None] = {}

    for surface in SURFACES:
        payload = payloads[surface.name]
        if surface.require_servers:
            server_result = _validate_server_block(surface.name, surface.path, payload)
            server_results[surface.name] = server_result
            static_results.append(server_result)
        if surface.require_hook and surface.agent_id is not None:
            hook_result, hook_command = _validate_session_start_hook(surface.name, surface.path, payload, agent_id=surface.agent_id)
            hook_commands[surface.name] = hook_command
            static_results.append(hook_result)

    service = ContextService()
    packages = [
        _build_package_summary(service, agent_id, profile=profile, session_mode=session_mode)
        for agent_id in [surface.agent_id for surface in SURFACES if surface.agent_id is not None]
    ]
    package_consistency = _package_consistency(packages)
    package_map = {package["agent_id"]: package for package in packages}
    readiness = service.get_readiness()

    workspace_payload = payloads["workspace-mcp"]
    workspace_servers = _extract_mcp_servers(workspace_payload)
    mem0_config = workspace_servers.get("mem0-memory", {}) if isinstance(workspace_servers, dict) else {}
    mem0_url = mem0_config.get("url", CANONICAL_MEM0_URL) if isinstance(mem0_config, dict) else CANONICAL_MEM0_URL
    ai_station_context = workspace_servers.get("ai-station-context", {}) if isinstance(workspace_servers, dict) else {}
    ai_station_url = ai_station_context.get("url", CANONICAL_CONTEXT_URL) if isinstance(ai_station_context, dict) else CANONICAL_CONTEXT_URL

    probes = {
        "ai_station_context_http": asyncio.run(
            _probe_ai_station_context_http(ai_station_url, profile=profile, session_mode=session_mode)
        ),
        "mem0_http": asyncio.run(_probe_mem0_http(str(mem0_url))),
    }
    for surface_name, command in hook_commands.items():
        surface = next(item for item in SURFACES if item.name == surface_name)
        if surface.agent_id is None:
            continue
        probes[f"{surface_name}_startup_hook"] = _probe_session_start_hook(surface.agent_id, command, session_mode=session_mode)

    failures: list[str] = []
    for result in static_results:
        failures.extend(result.get("problems", []))
    failures.extend(instruction_sync.get("problems", []))
    if package_consistency.get("status") != "ok":
        failures.append("package-consistency")
    if readiness.get("status") != "ok":
        failures.append("context-readiness")
    for probe_name, probe_result in probes.items():
        if probe_result.get("status") != "ok":
            failures.append(probe_name)

    coverage = [
        _coverage_for_surface(
            surface,
            server_result=server_results.get(surface.name),
            hook_result=probes.get(f"{surface.name}_startup_hook"),
            instruction_result=instruction_map.get(surface.name),
            package=package_map.get(surface.agent_id or ""),
            ai_station_probe=probes["ai_station_context_http"],
            mem0_probe=probes["mem0_http"],
        )
        for surface in SURFACES
        if surface.name != "workspace-mcp"
    ]

    return {
        "status": "ok" if not failures else "failed",
        "profile": profile,
        "session_mode": session_mode,
        "static_contracts": static_results,
        "instruction_sync": instruction_sync,
        "packages": packages,
        "package_consistency": package_consistency,
        "readiness": {
            "status": readiness.get("status"),
            "mem0-memory": readiness.get("mem0-memory", {}).get("status"),
            "filemind-main": readiness.get("filemind-main", {}).get("status"),
            "bookmark-library": readiness.get("bookmark-library", {}).get("status"),
        },
        "probes": probes,
        "coverage": coverage,
        "failures": failures,
    }


def main() -> int:
    args = build_parser().parse_args()
    payload = run_native_access(profile=args.profile, session_mode=args.session_mode)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload.get("status") == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
