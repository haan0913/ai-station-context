from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


AI_STATION_ROOT = Path("C:/AI_STATION")
ROOT_AGENTS_PATH = AI_STATION_ROOT / "AGENTS.md"
HUB_AGENTS_PATH = AI_STATION_ROOT / "hub" / "AGENTS.md"
SHARED_APPENDIX_PATH = AI_STATION_ROOT / "hub" / "docs" / "SHARED_AGENT_PROMPT_APPENDIX.md"
CODEX_BOOTSTRAP_PATH = (
    AI_STATION_ROOT / "hub" / "agents" / "assistants" / ".codex" / "ATLAS_FORGE_BOOTSTRAP.md"
)

PRIORITY_AGENT_NAMES = ("codex", "claude", "gemini", "antigravity")


@dataclass(frozen=True)
class InstructionContract:
    name: str
    path: Path
    required_paths: tuple[Path, ...] = (ROOT_AGENTS_PATH, HUB_AGENTS_PATH, SHARED_APPENDIX_PATH)
    required_markers: tuple[str, ...] = (
        "Minimal-Change Engineering Guardrails",
        "mem0-memory",
        "handoff",
    )
    required_any_markers: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("context_path", ("get_context_package", "ensure_context_ready.py", "ai-station-context")),
    )
    stale_conflicts: tuple[tuple[str, str], ...] = (
        ("legacy-kimi-filemind-runtime", r"C:\Users\amirk\.kimi\owl-agent\.venv"),
        ("memmachine-active-memory", "MemMachine is the active shared memory"),
    )


CONTRACTS = {
    "codex": InstructionContract(
        name="codex",
        path=AI_STATION_ROOT / "hub" / "agents" / "assistants" / ".codex" / "ATLAS_FORGE_BOOTSTRAP.md",
        required_paths=(HUB_AGENTS_PATH, SHARED_APPENDIX_PATH),
        required_markers=(
            "Minimal-Change Bias",
            "mem0-memory",
            "handoff",
        ),
        required_any_markers=(
            ("context_path", ("get_context_package", "ai-station-context")),
        ),
    ),
    "claude": InstructionContract(
        name="claude",
        path=AI_STATION_ROOT / "hub" / "agents" / "assistants" / ".claude" / "CLAUDE.md",
        required_any_markers=(
            ("context_path", ("ensure_context_ready.py --agent-id claude", "ai-station-context")),
        ),
    ),
    "gemini": InstructionContract(
        name="gemini",
        path=AI_STATION_ROOT / "hub" / "agents" / "assistants" / ".gemini" / "GEMINI.md",
        required_any_markers=(
            ("context_path", ("ensure_context_ready.py --agent-id gemini", "ai-station-context")),
        ),
    ),
    "antigravity": InstructionContract(
        name="antigravity",
        path=AI_STATION_ROOT
        / "hub"
        / "agents"
        / "assistants"
        / ".antigravity"
        / "ATLAS_FORGE_INSTRUCTIONS.md",
        required_any_markers=(
            ("context_path", ("mcp_config.json", "ai-station-context")),
        ),
    ),
}


def _normalize(value: str) -> str:
    return value.replace("/", "\\").casefold()


def _path_present(text: str, path: Path) -> bool:
    normalized = _normalize(text)
    expected = _normalize(str(path))
    return expected in normalized


def _marker_present(text: str, marker: str) -> bool:
    return marker.casefold() in text.casefold()


def _guardrail_body_copies(text: str) -> int:
    """Count copied guardrail body bullets outside the canonical shared appendix.

    Local adapters should point at the shared appendix instead of copying the
    rule body and risking divergence. The marker/header itself is allowed.
    """

    body_markers = (
        "Keep the solution as small as the request allows",
        "Make surgical edits",
        "Clean up only your own mess",
        "Dependency gate",
    )
    lowered = text.casefold()
    return sum(1 for marker in body_markers if marker.casefold() in lowered)


def validate_instruction_contract(contract: InstructionContract) -> dict[str, Any]:
    problems: list[str] = []
    if not contract.path.exists():
        return {
            "name": contract.name,
            "path": str(contract.path),
            "status": "failed",
            "found_paths": {},
            "found_markers": {},
            "found_any_markers": {},
            "stale_conflicts": [],
            "guardrail_body_copies": 0,
            "problems": [f"Instruction adapter missing: {contract.path}"],
        }

    text = contract.path.read_text(encoding="utf-8", errors="replace")

    found_paths = {str(path): _path_present(text, path) for path in contract.required_paths}
    for path, found in found_paths.items():
        if not found:
            problems.append(f"{contract.name} does not reference required shared path: {path}")

    found_markers = {marker: _marker_present(text, marker) for marker in contract.required_markers}
    for marker, found in found_markers.items():
        if not found:
            problems.append(f"{contract.name} does not reference required marker: {marker}")

    found_any_markers: dict[str, dict[str, bool]] = {}
    for label, markers in contract.required_any_markers:
        found_any_markers[label] = {marker: _marker_present(text, marker) for marker in markers}
        if not any(found_any_markers[label].values()):
            problems.append(f"{contract.name} does not reference any marker for {label}: {', '.join(markers)}")

    stale_conflicts = [
        {"name": name, "pattern": pattern}
        for name, pattern in contract.stale_conflicts
        if re.search(re.escape(pattern), text, flags=re.IGNORECASE)
    ]
    for conflict in stale_conflicts:
        problems.append(f"{contract.name} contains stale conflicting instruction: {conflict['name']}")

    guardrail_body_copies = 0
    if contract.path != SHARED_APPENDIX_PATH:
        guardrail_body_copies = _guardrail_body_copies(text)
        if guardrail_body_copies:
            problems.append(
                f"{contract.name} copies {guardrail_body_copies} Minimal-Change guardrail body markers "
                "instead of importing the shared appendix."
            )

    return {
        "name": contract.name,
        "path": str(contract.path),
        "status": "ok" if not problems else "failed",
        "found_paths": found_paths,
        "found_markers": found_markers,
        "found_any_markers": found_any_markers,
        "stale_conflicts": stale_conflicts,
        "guardrail_body_copies": guardrail_body_copies,
        "problems": problems,
    }


def validate_instruction_sync(agent_names: tuple[str, ...] = PRIORITY_AGENT_NAMES) -> dict[str, Any]:
    reference_paths = (ROOT_AGENTS_PATH, HUB_AGENTS_PATH, SHARED_APPENDIX_PATH, CODEX_BOOTSTRAP_PATH)
    reference_results = {str(path): path.exists() for path in reference_paths}
    problems = [f"Canonical instruction reference missing: {path}" for path, exists in reference_results.items() if not exists]

    agent_results = []
    for name in agent_names:
        contract = CONTRACTS[name]
        result = validate_instruction_contract(contract)
        agent_results.append(result)
        problems.extend(result.get("problems", []))

    shared_text = SHARED_APPENDIX_PATH.read_text(encoding="utf-8", errors="replace") if SHARED_APPENDIX_PATH.exists() else ""
    shared_guardrail_present = "## Minimal-Change Engineering Guardrails" in shared_text
    if not shared_guardrail_present:
        problems.append("Shared appendix is missing the Minimal-Change Engineering Guardrails section.")

    return {
        "status": "ok" if not problems else "failed",
        "required_agents": list(agent_names),
        "reference_paths": reference_results,
        "shared_guardrail_present": shared_guardrail_present,
        "agents": agent_results,
        "problems": problems,
    }
