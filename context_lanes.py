from __future__ import annotations

import shutil
from pathlib import Path
import re
from typing import Any

from context_config import AI_STATION_ROOT


CONTEXT_LANES_VERSION = "2026-04-28.context_lanes.v1"

OBSIDIAN_VAULT = AI_STATION_ROOT / "hub" / "notes" / "obsidian-vault"
NOTEBOOKLM_ROOT = OBSIDIAN_VAULT / "30_NotebookLM"
NOTEBOOKLM_SOURCE_PACKS = NOTEBOOKLM_ROOT / "source_packs"
NOTEBOOKLM_QUERIES = NOTEBOOKLM_ROOT / "queries"
NOTEBOOKLM_EXPORTS = NOTEBOOKLM_ROOT / "exports"
USER_NPM_BIN = Path("C:/Users/amirk/AppData/Roaming/npm")

LANE_ORDER = (
    "mem0-memory",
    "obsidian-qmd",
    "notebooklm",
    "filemind-main",
    "bookmark-library",
)

_OBSIDIAN_QMD_MATCH_TERMS = (
    "obsidian",
    "qmd",
    "vault",
    "wiki",
    "wikilink",
    "backlink",
    "bases",
    "markdown library",
    "markdown note",
    "10_wiki",
    "20_projects",
    "30_notebooklm",
)

_NOTEBOOKLM_MATCH_TERMS = (
    "notebooklm",
    "notebooklm-py",
    "source pack",
    "source packs",
    "notebooklm query",
    "notebooklm export",
)

_SECRET_SOURCE_TERMS = {
    "secret",
    "secrets",
    "credential",
    "credentials",
    "token",
    "tokens",
    "apikey",
    "api_key",
    "password",
    "passwd",
    "pwd",
    "private",
    "key",
    "keys",
}
_SECRET_SOURCE_FILENAMES = {
    ".env",
    ".env.local",
    ".env.production",
    ".npmrc",
    ".pypirc",
    ".netrc",
    "credentials",
    "credentials.json",
    "secrets.json",
    "tokens.json",
}
_SECRET_SOURCE_EXTENSIONS = {".env", ".key", ".pem", ".p12", ".pfx", ".kdbx", ".age", ".gpg"}


def is_secret_like_source_path(path: str | Path) -> bool:
    """Return True when a file path must not be uploaded to NotebookLM."""

    normalized = str(path).replace("\\", "/").strip().lower()
    name = Path(normalized).name
    if name in _SECRET_SOURCE_FILENAMES or name.startswith(".env."):
        return True
    if Path(name).suffix in _SECRET_SOURCE_EXTENSIONS:
        return True
    tokens = {part for part in re.split(r"[^a-z0-9_]+", normalized) if part}
    return bool(tokens & _SECRET_SOURCE_TERMS)


def validate_notebooklm_source_path(path: str | Path) -> None:
    """Raise ValueError if a candidate source path is unsafe for NotebookLM."""

    if is_secret_like_source_path(path):
        raise ValueError(f"Secret-looking source paths are not NotebookLM-safe: {path}")


def _command_status(command: str) -> dict[str, Any]:
    command_path = shutil.which(command)
    if command_path is None:
        for directory in (AI_STATION_ROOT, USER_NPM_BIN):
            for suffix in (".ps1", ".cmd", ""):
                candidate = directory / f"{command}{suffix}"
                if candidate.exists():
                    command_path = str(candidate)
                    break
            if command_path is not None:
                break
    return {
        "command": command,
        "available": command_path is not None,
        "path": command_path,
    }


def _path_status(path: Path) -> dict[str, Any]:
    return {
        "path": str(path),
        "exists": path.exists(),
    }


def _status_from_parts(*, required_paths: list[Path], required_commands: list[str]) -> dict[str, Any]:
    paths = [_path_status(path) for path in required_paths]
    commands = [_command_status(command) for command in required_commands]
    missing_paths = [item["path"] for item in paths if not item["exists"]]
    missing_commands = [item["command"] for item in commands if not item["available"]]
    status = "ok" if not missing_paths and not missing_commands else "degraded"
    payload: dict[str, Any] = {
        "status": status,
        "paths": paths,
        "commands": commands,
    }
    if missing_paths:
        payload["missing_paths"] = missing_paths
    if missing_commands:
        payload["missing_commands"] = missing_commands
    return payload


def match_context_lanes_for_query(query: str) -> list[str]:
    """Return non-FileMind lane ids that should be used directly for a query."""

    lower_query = query.lower()
    lanes: list[str] = []
    if any(term in lower_query for term in _OBSIDIAN_QMD_MATCH_TERMS):
        lanes.append("obsidian-qmd")
    if any(term in lower_query for term in _NOTEBOOKLM_MATCH_TERMS):
        lanes.append("notebooklm")
    return lanes


def build_context_lane_manifest(readiness: dict[str, Any] | None = None) -> dict[str, Any]:
    """Describe first-class context retrieval lanes without executing retrieval side effects."""

    readiness = readiness or {}
    mem0_status = dict(readiness.get("mem0-memory", {}))
    filemind_status = dict(readiness.get("filemind-main", {}))
    bookmark_status = dict(readiness.get("bookmark-library", {}))
    lanes = [
        {
            "lane_id": "mem0-memory",
            "label": "Mem0 durable memory",
            "authority_kind": "memory",
            "retrieval_surface": "mem0-memory MCP",
            "source_kind": "mem0_read_proxy",
            "status": {"status": mem0_status.get("status", "unknown")},
            "use_for": [
                "preferences",
                "decisions",
                "workflow_rules",
                "cross_session_facts",
                "project_history",
            ],
            "guardrails": [
                "Use for durable facts and decisions, not as file/content authority.",
                "Writes remain on the dedicated Mem0 surface, not through ai-station-context.",
            ],
        },
        {
            "lane_id": "obsidian-qmd",
            "label": "Obsidian vault via qmd",
            "authority_kind": "local_vault",
            "retrieval_surface": "qmd CLI collection obsidian",
            "source_kind": "qmd_cli",
            "status": _status_from_parts(required_paths=[OBSIDIAN_VAULT], required_commands=["qmd"]),
            "roots": [str(OBSIDIAN_VAULT)],
            "commands": [
                "qmd update",
                'qmd search "<topic>" -c obsidian -n 10 --json',
                'qmd query "<topic>" -c obsidian -n 10 --no-rerank --json',
            ],
            "use_for": [
                "human_readable_markdown",
                "wiki_notes",
                "project_notes",
                "notebooklm_outputs",
                "backlink_graph_context",
            ],
            "write_targets": [
                "00_System/reports",
                "10_Wiki",
                "20_Projects",
                "30_NotebookLM",
            ],
            "guardrails": [
                "Bypass FileMind for Obsidian-vault retrieval until FileMind is explicitly "
                "re-authorized for this lane.",
                "Open only specific qmd-returned notes or already-known paths.",
                "Do not print or upload secret-looking files.",
            ],
        },
        {
            "lane_id": "notebooklm",
            "label": "NotebookLM curated source-pack synthesis",
            "authority_kind": "external_synthesis",
            "retrieval_surface": "notebooklm-py CLI",
            "source_kind": "notebooklm_cli",
            "status": _status_from_parts(
                required_paths=[NOTEBOOKLM_SOURCE_PACKS, NOTEBOOKLM_QUERIES],
                required_commands=["notebooklm"],
            ),
            "roots": [
                str(NOTEBOOKLM_SOURCE_PACKS),
                str(NOTEBOOKLM_QUERIES),
                str(NOTEBOOKLM_EXPORTS),
            ],
            "commands": [
                "notebooklm status",
                'notebooklm source add "<curated-source-file>"',
                'notebooklm ask "<prompt>" --json',
                "notebooklm metadata --json",
            ],
            "use_for": [
                "curated_multi_source_synthesis",
                "research_question_answering",
                "source_pack_review",
            ],
            "write_targets": [
                "30_NotebookLM/source_packs",
                "30_NotebookLM/queries",
                "30_NotebookLM/exports",
                "10_Wiki",
            ],
            "guardrails": [
                "Use only curated source packs or explicit safe URLs.",
                "Never upload a whole vault, raw agent home, or secret-looking file.",
                "Validate candidate paths with validate_notebooklm_source_path before source add.",
                "Treat answers as provisional until verified against local sources before "
                "distilling to 10_Wiki or canonical docs.",
            ],
        },
        {
            "lane_id": "filemind-main",
            "label": "FileMind workspace index",
            "authority_kind": "dataset",
            "retrieval_surface": "ai-station-context semantic_search",
            "source_kind": "filemind",
            "status": {"status": filemind_status.get("status", "unknown")},
            "use_for": [
                "workspace_files",
                "code",
                "docs",
                "configs",
            ],
            "guardrails": [
                "Treat as degraded while editing FileMind or ai-station-context.",
                "Use filesystem authority for live edits and verification.",
            ],
        },
        {
            "lane_id": "bookmark-library",
            "label": "Bookmark/Twitter research library",
            "authority_kind": "dataset",
            "retrieval_surface": "ai-station-context semantic_search",
            "source_kind": "bookmark_semantic",
            "status": {"status": bookmark_status.get("status", "unknown")},
            "use_for": [
                "curated_research",
                "bookmarks",
                "papers",
                "external_reference_memory",
            ],
            "guardrails": [
                "Use as research leads and citations, not as implementation proof by itself.",
                "Verify claims from primary or local sources before code changes.",
            ],
        },
    ]
    return {
        "lane_manifest_version": CONTEXT_LANES_VERSION,
        "lanes": lanes,
        "default_order": list(LANE_ORDER),
        "routing_policy": {
            "obsidian-qmd": {
                "match_terms": list(_OBSIDIAN_QMD_MATCH_TERMS),
                "execution": "agent_cli",
                "notes": "Use qmd directly; semantic_search does not proxy this lane.",
            },
            "notebooklm": {
                "match_terms": list(_NOTEBOOKLM_MATCH_TERMS),
                "execution": "agent_cli",
                "notes": "Check notebooklm status and use curated source packs only.",
                "source_path_validator": "validate_notebooklm_source_path",
            },
        },
    }
