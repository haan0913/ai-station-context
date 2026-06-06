from __future__ import annotations

import json
from pathlib import Path
from time import perf_counter, time
from typing import Any

from bookmark_adapter import get_document as get_bookmark_document
from bookmark_adapter import get_live_status as get_bookmark_status
from bookmark_adapter import get_manifest as get_bookmark_manifest
from bookmark_adapter import search as search_bookmarks
from circuit_breaker import CircuitBreaker
from context_config import AI_STATION_ROOT, CONTEXT_CACHE_DIR, ensure_context_dirs, load_context_documents
from context_fragments import annotate_results_with_context_fragments
from context_lanes import build_context_lane_manifest, match_context_lanes_for_query
from filemind_adapter import get_document as get_filemind_document
from filemind_adapter import get_live_status as get_filemind_status
from filemind_adapter import get_manifest as get_filemind_manifest
from filemind_adapter import search as search_filemind
from fusion import DEFAULT_AUTHORITY_WEIGHTS, DEFAULT_RRF_K, weighted_rrf_fuse
from mem0_adapter import DEFAULT_USER_ID as DEFAULT_MEMORY_USER_ID
from mem0_adapter import get_document as get_mem0_document
from mem0_adapter import get_live_status as get_mem0_status
from mem0_adapter import get_manifest as get_mem0_manifest
from mem0_adapter import search as search_mem0
from observability import current_trace_id, record_event
from operations import get_backup_settings, query_operator_status, test_http_endpoint
from plan_contract import validate_plan_alignment
from runtime import apply_offline_env, get_runtime_status
from skill_router_advisory import build_skill_router_advisory
from semantic_router import (
    SEMANTIC_MULTI_DATASET_THRESHOLD,
    SEMANTIC_SINGLE_DATASET_THRESHOLD,
    SemanticRouter,
)
from service_registry import build_service_snapshot
from task_binding import (
    DEFAULT_TASKS_JSON,
    build_context_package_evidence,
    build_next_task_brief,
    build_task_packet,
    compact_task,
    default_task_id,
    load_task,
    validate_context_package_direct_evidence,
)


MEMORY_TERMS = (
    "preference",
    "prefer",
    "remember",
    "decision",
    "decide",
    "history",
    "workflow rule",
    "what did we decide",
    "why did we choose",
)
FILE_TERMS = (
    "file",
    "code",
    "config",
    "script",
    "repo",
    "folder",
    "readme",
    "workspace",
    "path",
)
BOOKMARK_TERMS = (
    "bookmark",
    "research",
    "paper",
    "thread",
    "tweet",
    "x.com",
    "twitter",
    "resource",
    "reference",
)
CONTEXT_TERMS = (
    "ai_station",
    "authority",
    "canonical",
    "context layer",
    "current_context_status",
    "dataset routing",
    "handoff",
    "manifest",
    "mcp",
    "mem0",
    "operator mode",
    "plan alignment",
    "policy",
    "qdrant",
    "routing",
    "semantic front door",
    "service snapshot",
    "shared qdrant",
)

ATLAS_FORGE_QUEUE_PATH = AI_STATION_ROOT / "hub" / "agents" / "assistants" / ".codex" / "memories" / "deferred_memory_candidates.jsonl"
ATLAS_FORGE_BOOTSTRAP_NOTE_PATH = AI_STATION_ROOT / "hub" / "agents" / "assistants" / ".codex" / "ATLAS_FORGE_BOOTSTRAP.md"
ATLAS_FORGE_RULES_PATH = AI_STATION_ROOT / "hub" / "agents" / "assistants" / ".codex" / "rules"
SELF_HOSTING_SUBSYSTEMS = {
    "mem0-memory": {
        "label": "Mem0",
        "roots": [str(AI_STATION_ROOT / "projects" / "source" / "mem0")],
        "warning": "If the active task is modifying Mem0, skip live memory reads and writes for that task and buffer durable memory candidates locally.",
    },
    "filemind-main": {
        "label": "FileMind",
        "roots": [str(AI_STATION_ROOT / "filemind")],
        "warning": "If the active task is modifying FileMind, prefer native filesystem search/read plus canonical docs instead of semantic retrieval for that task.",
    },
    "ai-station-context": {
        "label": "AI_STATION context layer",
        "roots": [str(AI_STATION_ROOT / "projects" / "source" / "ai_station_context")],
        "warning": "If the active task is modifying the context layer, treat routing and cached package guidance as advisory and verify behavior from local code and docs.",
    },
}
READINESS_DEPENDENCY_SERVICES = ("qdrant-shared", "filemind-api")
SERVICE_OUTPUT_CAPS = {
    "search_results": 10,
    "memory_results": 10,
    "result_snippet_chars": 500,
    "git_dirty_sample_limit": 12,
}
DIRECT_MODE_STARTUP_REQUIREMENTS = {
    "get_context_package": False,
    "ai_station_context_readiness": False,
    "filemind_readiness": False,
    "bookmark_semantic_retrieval_readiness": False,
    "semantic_retrieval_readiness": False,
    "extended_stack_health": False,
}
DIRECT_MODE_FALLBACK_GUIDANCE = {
    "status": "available",
    "mode": "Direct Mode",
    "guidance": (
        "Ordinary Codex/SessionStart kickoff can continue with direct local evidence: "
        "instructions, diagnosis lock, active task marker, Task Master packet, Git/worktree "
        "visibility, targeted filesystem reads, rg, tests, validators, logs, and local docs."
    ),
    "steps": [
        "Read local AGENTS/runbook/task instructions directly.",
        "Check diagnosis lock and active_task.txt.",
        "Load the exact Task Master packet when a task id is known.",
        "Inspect narrow Git/worktree state for the target files.",
        "Retrieve and verify with direct filesystem reads, rg, tests, validators, logs, and local docs.",
    ],
}


class ContextService:
    READINESS_CACHE_TTL_SECONDS = 30
    READY_PACKAGE_MAX_AGE_SECONDS = 900
    ADAPTER_FAILURE_THRESHOLD = 3
    ADAPTER_RECOVERY_TIMEOUT_SECONDS = 30

    def __init__(self) -> None:
        ensure_context_dirs()
        apply_offline_env()
        self.documents = load_context_documents()
        self._semantic_router = SemanticRouter()
        self._readiness_cache: dict[str, Any] | None = None
        self._readiness_cache_at: float = 0.0
        self._adapter_breakers = {
            "mem0-memory": CircuitBreaker(
                failure_threshold=self.ADAPTER_FAILURE_THRESHOLD,
                recovery_timeout_seconds=self.ADAPTER_RECOVERY_TIMEOUT_SECONDS,
            ),
            "filemind-main": CircuitBreaker(
                failure_threshold=self.ADAPTER_FAILURE_THRESHOLD,
                recovery_timeout_seconds=self.ADAPTER_RECOVERY_TIMEOUT_SECONDS,
            ),
            "bookmark-library": CircuitBreaker(
                failure_threshold=self.ADAPTER_FAILURE_THRESHOLD,
                recovery_timeout_seconds=self.ADAPTER_RECOVERY_TIMEOUT_SECONDS,
            ),
        }

    def _cap_limit(self, requested: int, *, kind: str) -> tuple[int, dict[str, Any]]:
        cap_key = "memory_results" if kind == "memory" else "search_results"
        cap = int(SERVICE_OUTPUT_CAPS[cap_key])
        normalized = max(1, int(requested or 1))
        effective = min(normalized, cap)
        return effective, {
            "kind": kind,
            "requested_limit": requested,
            "effective_limit": effective,
            "max_results": cap,
            "result_snippet_chars": SERVICE_OUTPUT_CAPS["result_snippet_chars"],
        }

    def _cap_results(self, results: list[dict[str, Any]], *, snippet_chars: int | None = None) -> list[dict[str, Any]]:
        limit = int(snippet_chars or SERVICE_OUTPUT_CAPS["result_snippet_chars"])
        capped: list[dict[str, Any]] = []
        for item in results:
            updated = dict(item)
            snippet = updated.get("snippet")
            if isinstance(snippet, str) and len(snippet) > limit:
                updated["snippet"] = snippet[: max(0, limit - 1)].rstrip() + "…"
                metadata = dict(updated.get("metadata") or {})
                metadata["snippet_truncated_by_context_service"] = True
                metadata["snippet_original_chars"] = len(snippet)
                updated["metadata"] = metadata
            capped.append(updated)
        return capped

    def list_datasets(self, status_overrides: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
        status_overrides = status_overrides or {}
        static_datasets = {
            str(item.get("dataset_id")): dict(item)
            for item in self.documents["datasets"].get("datasets", [])
        }

        def _manifest(dataset_id: str, loader: Any) -> dict[str, Any]:
            if dataset_id not in status_overrides:
                return loader()
            manifest = dict(static_datasets.get(dataset_id, {}))
            manifest["status"] = status_overrides[dataset_id]
            return manifest

        mem0_manifest = _manifest("mem0-memory", get_mem0_manifest)
        filemind_manifest = _manifest("filemind-main", get_filemind_manifest)
        bookmark_manifest = _manifest("bookmark-library", get_bookmark_manifest)
        return {
            "manifest_version": self.documents["datasets"].get("manifest_version", "unknown"),
            "datasets": [
                mem0_manifest,
                filemind_manifest,
                bookmark_manifest,
            ],
        }

    def list_context_lanes(self, readiness: dict[str, Any] | None = None) -> dict[str, Any]:
        """List first-class retrieval lanes, including non-FileMind agent-operated lanes."""

        return build_context_lane_manifest(readiness=readiness)

    def _probe_dependency_statuses(self, service_snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
        services = service_snapshot.get("services", {})
        statuses: dict[str, dict[str, Any]] = {}
        for service_id in READINESS_DEPENDENCY_SERVICES:
            entry = dict(services.get(service_id, {}))
            probe_url = str(entry.get("health_url") or entry.get("url") or "").strip()
            payload: dict[str, Any] = {
                "status": "unknown",
                "probe_url": probe_url or None,
                "transport": entry.get("transport"),
                "profile": entry.get("profile"),
                "depends_on": list(entry.get("depends_on", [])),
            }
            if not entry:
                payload["status"] = "degraded"
                payload["error"] = "Service registry entry is missing."
                statuses[service_id] = payload
                continue
            if not probe_url:
                payload["status"] = "degraded"
                payload["error"] = "No live probe URL is configured."
                statuses[service_id] = payload
                continue
            probe_ok = test_http_endpoint(probe_url)
            payload["live_probe"] = {"ok": probe_ok}
            payload["status"] = "ok" if probe_ok else "degraded"
            if not probe_ok:
                payload["error"] = f"Live probe failed for {probe_url}"
            statuses[service_id] = payload
        return statuses

    def get_readiness(self, *, force_refresh: bool = False) -> dict[str, Any]:
        cache_age_seconds = time() - self._readiness_cache_at
        if (
            not force_refresh
            and self._readiness_cache
            and cache_age_seconds < self.READINESS_CACHE_TTL_SECONDS
        ):
            cached_payload = dict(self._readiness_cache)
            cached_payload["probe_context"] = {
                **dict(cached_payload.get("probe_context", {})),
                "source": "cache",
                "age_seconds": round(cache_age_seconds, 2),
                "cache_ttl_seconds": self.READINESS_CACHE_TTL_SECONDS,
            }
            return cached_payload

        observed_at = time()
        mem0 = get_mem0_status()
        filemind = get_filemind_status()
        bookmarks = get_bookmark_status()
        service_snapshot = build_service_snapshot()
        dependency_statuses = self._probe_dependency_statuses(service_snapshot)
        runtime_status = get_runtime_status()
        operations_status = {
            "status": query_operator_status(probe_http=False),
            "backup": get_backup_settings(),
        }
        component_statuses = [
            str(mem0.get("status", "unknown")),
            str(filemind.get("status", "unknown")),
            str(bookmarks.get("status", "unknown")),
            *[str(item.get("status", "unknown")) for item in dependency_statuses.values()],
        ]
        overall_status = "ok"
        if any(status == "failed" for status in component_statuses):
            overall_status = "failed"
        elif any(status != "ok" for status in component_statuses):
            overall_status = "degraded"

        payload = {
            "status": overall_status,
            "service_snapshot": service_snapshot,
            "runtime": runtime_status,
            "operations": operations_status,
            "mem0-memory": mem0,
            "filemind-main": filemind,
            "bookmark-library": bookmarks,
            "dependency_statuses": dependency_statuses,
            "probe_context": {
                "source": "live",
                "observed_at": round(observed_at, 3),
                "age_seconds": 0.0,
                "cache_ttl_seconds": self.READINESS_CACHE_TTL_SECONDS,
            },
        }
        self._readiness_cache = dict(payload)
        self._readiness_cache_at = observed_at
        return dict(payload)

    def get_health_summary(self) -> dict[str, Any]:
        service_snapshot = build_service_snapshot()
        runtime_status = get_runtime_status()
        plan_contract = self.documents["plan_contract"]
        return {
            "status": "ok" if not service_snapshot.get("port_conflicts") else "degraded",
            "service": "ai-station-context",
            "manifest_version": self.documents["datasets"].get("manifest_version", "unknown"),
            "policy_version": self.documents["authority_policy"].get("policy_version", "unknown"),
            "service_snapshot_version": service_snapshot.get("service_snapshot_version", "unknown"),
            "plan_contract_version": plan_contract.get("contract_version", "unknown"),
            "runtime": {
                "selected_source": runtime_status.get("selected_source"),
                "selected_python": runtime_status.get("selected_python"),
                "dedicated_runtime_ready": runtime_status.get("dedicated_runtime_ready"),
            },
            "operator_mode": query_operator_status(probe_http=False).get("mode"),
            "backup_root": get_backup_settings().get("backup_root"),
            "health_url": service_snapshot.get("services", {}).get("ai-station-context", {}).get("health_url"),
        }

    def _latest_context_package_cache_status(self) -> dict[str, Any]:
        candidates = sorted(
            CONTEXT_CACHE_DIR.glob("context_package.*.interactive.json"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        if not candidates:
            return {
                "status": "missing",
                "source": None,
                "age_seconds": None,
                "max_age_seconds": self.READY_PACKAGE_MAX_AGE_SECONDS,
                "used_for_status": False,
            }

        first_ignored: dict[str, Any] | None = None
        for candidate in candidates:
            age_seconds = max(0.0, time() - candidate.stat().st_mtime)
            cache_status: dict[str, Any] = {
                "source": str(candidate),
                "age_seconds": round(age_seconds, 2),
                "max_age_seconds": self.READY_PACKAGE_MAX_AGE_SECONDS,
                "used_for_status": False,
            }
            try:
                payload = json.loads(candidate.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                ignored = {
                    **cache_status,
                    "status": "invalid",
                    "error": f"invalid_json: {exc}",
                }
                if first_ignored is None:
                    first_ignored = ignored
                continue
            if age_seconds > self.READY_PACKAGE_MAX_AGE_SECONDS:
                ignored = {
                    **cache_status,
                    "status": "stale",
                    "reason": "older_than_ready_package_max_age",
                }
                if first_ignored is None:
                    first_ignored = ignored
                continue
            if isinstance(payload, dict):
                payload["_cache_path"] = str(candidate)
                payload["_cache_age_seconds"] = round(age_seconds, 2)
                return {**cache_status, "status": "fresh", "_package": payload}
        return first_ignored or {
            "status": "missing",
            "source": None,
            "age_seconds": None,
            "max_age_seconds": self.READY_PACKAGE_MAX_AGE_SECONDS,
            "used_for_status": False,
        }

    def _latest_cached_context_package(self) -> dict[str, Any] | None:
        cache_status = self._latest_context_package_cache_status()
        package = cache_status.get("_package")
        return dict(package) if isinstance(package, dict) else None

    def _resolve_profile(self, requested_profile: str) -> tuple[str, dict[str, Any]]:
        profile_map = self.documents["profiles"].get("profiles", {})
        if requested_profile in profile_map:
            return requested_profile, dict(profile_map[requested_profile])
        return "base", dict(profile_map.get("base", {}))

    def _readiness_summary(self, readiness: dict[str, Any]) -> dict[str, Any]:
        authority_statuses = {
            "mem0-memory": str(readiness.get("mem0-memory", {}).get("status", "unknown")),
            "filemind-main": str(readiness.get("filemind-main", {}).get("status", "unknown")),
            "bookmark-library": str(readiness.get("bookmark-library", {}).get("status", "unknown")),
        }
        dependency_statuses = {
            name: str(status.get("status", "unknown"))
            for name, status in (readiness.get("dependency_statuses") or {}).items()
        }
        degraded_authorities = [name for name, status in authority_statuses.items() if status != "ok"]
        degraded_dependencies = [name for name, status in dependency_statuses.items() if status != "ok"]
        degraded_components = degraded_authorities + degraded_dependencies
        return {
            "overall_status": str(readiness.get("status", "unknown")),
            "authority_statuses": authority_statuses,
            "dependency_statuses": dependency_statuses,
            "degraded_authorities": degraded_authorities,
            "degraded_dependencies": degraded_dependencies,
            "degraded_components": degraded_components,
            "multiple_systems_degraded": len(degraded_components) > 1,
            "memory_write_mode": readiness.get("mem0-memory", {}).get("policy", {}).get("write_mode"),
            "memory_min_confidence": readiness.get("mem0-memory", {}).get("policy", {}).get("min_confidence"),
            "context_operator_mode": readiness.get("operations", {}).get("status", {}).get("mode"),
            "probe_source": readiness.get("probe_context", {}).get("source"),
            "probe_age_seconds": readiness.get("probe_context", {}).get("age_seconds"),
        }

    def _direct_mode_fallback_guidance(self) -> dict[str, Any]:
        guidance = dict(DIRECT_MODE_FALLBACK_GUIDANCE)
        guidance["steps"] = list(DIRECT_MODE_FALLBACK_GUIDANCE["steps"])
        return guidance

    def _build_direct_mode_startup_diagnostics(
        self,
        *,
        readiness: dict[str, Any],
        cache_status: dict[str, Any],
        plan_alignment: dict[str, Any],
    ) -> dict[str, Any]:
        degraded_services: list[dict[str, Any]] = []
        acceptance_states = {
            "service_down": False,
            "slow_ready": False,
            "stale_cache_package": cache_status.get("status") == "stale",
            "missing_backend": False,
        }

        def _is_missing_backend(status_payload: dict[str, Any]) -> bool:
            status_text = str(status_payload.get("status", "unknown")).lower()
            error_text = str(status_payload.get("error") or status_payload.get("reason") or "").lower()
            return status_text in {"missing", "unknown"} or "missing" in error_text or "not found" in error_text

        def _add_degraded_service(
            service: str,
            *,
            category: str,
            status: str,
            reasons: list[str],
            payload: dict[str, Any] | None = None,
        ) -> None:
            payload = payload or {}
            if _is_missing_backend(payload):
                acceptance_states["missing_backend"] = True
            degraded_services.append(
                {
                    "service": service,
                    "category": category,
                    "status": status,
                    "reasons": reasons,
                    "required_for_ordinary_startup": False,
                }
            )

        operations = readiness.get("operations") if isinstance(readiness.get("operations"), dict) else {}
        operator_status = operations.get("status") if isinstance(operations.get("status"), dict) else {}
        context_reasons: list[str] = []
        mode = str(operator_status.get("mode", "unknown"))
        if mode in {"stopped", "not-installed", "unavailable", "unknown"}:
            acceptance_states["service_down"] = True
            context_reasons.append(f"operator mode is {mode!r}")
        http_status = operator_status.get("http") if isinstance(operator_status.get("http"), dict) else {}
        if http_status.get("probed"):
            if http_status.get("health_ok") is False:
                acceptance_states["service_down"] = True
                context_reasons.append("health endpoint probe failed")
            if http_status.get("ready_ok") is False:
                acceptance_states["slow_ready"] = True
                context_reasons.append("ready endpoint did not report ready during diagnostic probe")
        if context_reasons:
            _add_degraded_service(
                "ai-station-context",
                category="context-service",
                status="degraded",
                reasons=context_reasons,
                payload=operator_status,
            )

        for service_id in ("mem0-memory", "filemind-main", "bookmark-library"):
            status_payload = readiness.get(service_id) if isinstance(readiness.get(service_id), dict) else {}
            status = str(status_payload.get("status", "unknown"))
            if status == "ok":
                continue
            reasons = [f"status={status!r}"]
            if status_payload.get("error"):
                reasons.append(str(status_payload["error"]))
            _add_degraded_service(
                service_id,
                category="optional-authority",
                status=status,
                reasons=reasons,
                payload=status_payload,
            )

        dependency_statuses = readiness.get("dependency_statuses")
        if isinstance(dependency_statuses, dict):
            for service_id, dependency_payload in dependency_statuses.items():
                status_payload = dependency_payload if isinstance(dependency_payload, dict) else {}
                status = str(status_payload.get("status", "unknown"))
                if status == "ok":
                    continue
                reasons = [f"status={status!r}"]
                if status_payload.get("error"):
                    reasons.append(str(status_payload["error"]))
                _add_degraded_service(
                    str(service_id),
                    category="optional-dependency",
                    status=status,
                    reasons=reasons,
                    payload=status_payload,
                )

        if cache_status.get("status") in {"stale", "invalid"}:
            reasons = [f"cache status={cache_status.get('status')!r}"]
            if cache_status.get("reason"):
                reasons.append(str(cache_status["reason"]))
            if cache_status.get("error"):
                reasons.append(str(cache_status["error"]))
            _add_degraded_service(
                "context-package-cache",
                category="cached-package",
                status=str(cache_status.get("status")),
                reasons=reasons,
                payload=cache_status,
            )

        if plan_alignment.get("status") == "failed":
            _add_degraded_service(
                "context-plan-alignment",
                category="context-diagnostic",
                status="failed",
                reasons=["plan alignment failed for context-layer readiness"],
                payload=plan_alignment,
            )

        return {
            "status": "degraded" if degraded_services else "ok",
            "context_layer_use": "explicit-use-or-diagnostic",
            "required_for_ordinary_startup": False,
            "ordinary_startup_requires": dict(DIRECT_MODE_STARTUP_REQUIREMENTS),
            "direct_mode_fallback": self._direct_mode_fallback_guidance(),
            "degraded_service_names": [item["service"] for item in degraded_services],
            "degraded_services": degraded_services,
            "acceptance_states": acceptance_states,
            "diagnostic_note": (
                "These diagnostics name optional context/extended-stack degradation. "
                "They do not convert ai-station-context, FileMind, bookmark/semantic retrieval, "
                "or Extended Stack health into ordinary Direct Mode startup blockers."
            ),
        }

    def _build_codex_bootstrap(
        self,
        *,
        readiness: dict[str, Any],
        authority: dict[str, Any],
        routing: dict[str, Any],
    ) -> dict[str, Any]:
        readiness_summary = self._readiness_summary(readiness)
        degraded_authorities = list(readiness_summary.get("degraded_authorities", []))
        return {
            "mode": "prompt_mcp_preflight",
            "architecture_layers": [
                {"name": "weights", "role": "Model intelligence provided by the runtime/model host."},
                {"name": "context", "role": "Runtime input, retrieved materials, and current working set."},
                {"name": "harness", "role": "Tool routing, retries, degraded-mode handling, and verification behavior."},
                {
                    "name": "infrastructure",
                    "role": "Instruction hierarchy, permissions, state persistence, coordination, and shared services.",
                },
            ],
            "native_codex_sessionstart": {
                "status": "unverified",
                "checked_on": "2026-04-17",
                "guidance": "Direct Mode remains the ordinary startup default. Use prompt/MCP context packages only for explicit requests, diagnostics, or ai-station-context development.",
            },
            "workloop": ["preflight", "health_gate", "retrieve", "act", "verify", "distill"],
            "instruction_hierarchy": [
                {"level": "platform", "source": "Codex system/developer instructions", "purpose": "core runtime behavior"},
                {"level": "workspace", "source": str(AI_STATION_ROOT / "hub" / "AGENTS.md"), "purpose": "shared workspace rules"},
                {
                    "level": "shared_appendix",
                    "source": str(AI_STATION_ROOT / "hub" / "docs" / "SHARED_AGENT_PROMPT_APPENDIX.md"),
                    "purpose": "shared prompt guidance",
                },
                {
                    "level": "codex_local",
                    "source": str(ATLAS_FORGE_BOOTSTRAP_NOTE_PATH),
                    "purpose": "Codex-local bootstrap and degraded-mode guidance",
                },
                {
                    "level": "rules",
                    "source": str(ATLAS_FORGE_RULES_PATH),
                    "purpose": "operational allowlists and permission constraints only",
                },
            ],
            "preflight_checklist": [
                "Direct Mode is the ordinary startup default: local instructions, diagnosis lock, active task marker, Task Master packet, Git, and targeted file reads.",
                "Call get_context_package only on explicit request, for ai-station-context diagnostics/development, or when a task-specific acceptance gate requires it.",
                "Read readiness_summary before context-layer retrieval and degrade cleanly if optional authorities are unavailable.",
                "If the task is editing Mem0, FileMind, or ai-station-context itself, treat that subsystem as potentially unavailable or untrustworthy for the task.",
                "If skill_router_advisory is present, use it as an advisory selected/rejected shortlist and not as a hard skill gate.",
            ],
            "authority_order": authority.get("precedence", []),
            "tool_execution_policy": {
                "parallelize": [
                    "read_only_search",
                    "read_only_file_reads",
                    "status_checks",
                    "independent_dataset_lookups",
                ],
                "serialize": [
                    "file_edits",
                    "writes",
                    "mutating_shell_commands",
                    "destructive_operations",
                    "manual_patch_application",
                ],
                "guidance": "Parallelize safe retrieval and inspection work. Serialize mutations so state changes stay coherent and auditable.",
            },
            "context_management": {
                "principles": [
                    "Prefer targeted retrieval over stuffing large raw context into the model.",
                    "Keep the active working set and recent exchanges intact during summaries or handoffs.",
                    "Use previews, file paths, and concise citations instead of dumping large tool outputs when possible.",
                ],
                "cheap_first_compaction": ["reuse references", "snip stale bulk context", "summarize only when cheaper reduction fails"],
                "protected_tail": "Preserve the current working set and recent task steps when compacting or distilling.",
                "result_budgeting": "Large tool outputs should be reduced to the minimum useful preview plus a durable path or source reference whenever possible.",
                "task_packet_fast_path": "For a known Task Master id/subtask, call get_task_packet before full context retrieval or global search.",
            },
            "when_to_search_memory_first": [
                "Search Mem0 first for preferences, decisions, workflow rules, cross-session facts, and project history.",
                "Search memory before writing when a stable fact may already exist.",
            ],
            "routing_rules": {
                "direct_sources_first": ["files", "code", "docs", "configs", "workspace_content", "task_state", "runtime_evidence"],
                "memory_optional": ["preferences", "decisions", "workflow_rules", "cross_session_facts", "project_history"],
                "filemind_optional": ["explicit_retrieval_tasks", "filemind_development", "benchmark_or_trust_gate_checks"],
                "bookmark_optional": ["curated_research", "bookmarks", "papers", "external_reference_memory"],
                "context_lanes": [
                    {
                        "lane_id": lane.get("lane_id"),
                        "retrieval_surface": lane.get("retrieval_surface"),
                        "use_for": lane.get("use_for", []),
                    }
                    for lane in build_context_lane_manifest(readiness=readiness).get("lanes", [])
                ],
                "external_web_fallback": authority.get("fallback", {}).get("interactive", {}),
                "default_multi_dataset_targets": routing.get("cross_dataset_behavior", {}).get(
                    "default_multi_dataset_targets", []
                ),
            },
            "degraded_mode": {
                "memory": {
                    "trigger": "Mem0 is unavailable or the active task is editing Mem0.",
                    "behavior": "Skip live memory reads and writes for the task. Use docs plus local files, then buffer durable memory candidates for later flush.",
                    "buffer_path": str(ATLAS_FORGE_QUEUE_PATH),
                },
                "semantic_retrieval": {
                    "trigger": "FileMind or ai-station-context is unavailable or the active task is editing either subsystem.",
                    "behavior": "Use native filesystem search/read plus canonical docs instead of semantic retrieval for that task.",
                },
                "multi_system": {
                    "trigger": "Multiple local authorities are degraded.",
                    "behavior": "Continue in docs/filesystem mode and label outcomes as degraded-verification results instead of implying normal retrieval happened.",
                    "degraded_authorities": degraded_authorities,
                },
            },
            "self_hosting_awareness": {
                "summary": "Do not rely on a subsystem as authoritative while the active task is directly modifying that subsystem.",
                "detection_hint": "If the current task's primary paths fall under one of these roots, treat that subsystem as degraded for the task even if its service health looks OK.",
                "subsystems": SELF_HOSTING_SUBSYSTEMS,
            },
            "state_persistence": {
                "durable_docs": [str(AI_STATION_ROOT / "hub" / "docs"), str(AI_STATION_ROOT / "hub" / "memory")],
                "shared_memory": "mem0-memory",
                "deferred_queue_path": str(ATLAS_FORGE_QUEUE_PATH),
                "coordination_style": "disk-backed state with explicit file locking for deferred memory queues and future task coordination helpers",
            },
            "extension_surfaces": [
                "shared prompt docs",
                "Codex-local bootstrap notes",
                "skills",
                "plugins",
                "MCP servers",
                "hooks when a real runtime hook surface is verified",
                "external helper scripts",
            ],
            "distillation": {
                "durable_first": True,
                "candidate_count_min": 1,
                "candidate_count_max": 5,
                "write_categories": readiness.get("mem0-memory", {}).get("policy", {}).get("allowed_categories", []),
                "deferred_queue_path": str(ATLAS_FORGE_QUEUE_PATH),
                "bootstrap_note_path": str(ATLAS_FORGE_BOOTSTRAP_NOTE_PATH),
                "flush_after": ["major sessions", "handoffs"],
                "reflection_tool": "flush_memory_reflection",
            },
            "prompt_blocks": [
                "dependency_checks",
                "tool_persistence_rules",
                "verification_loop",
                "citation_rules",
                "completeness_contract",
            ],
            "readiness_summary": readiness_summary,
        }

    def get_ready_summary(self) -> dict[str, Any]:
        cache_status = self._latest_context_package_cache_status()
        readiness = self.get_readiness(force_refresh=False)
        profile, profile_config = self._resolve_profile("base")
        plan_alignment = validate_plan_alignment(
            {
                "profile": profile,
                "active_mcp_servers": profile_config.get("mcp_servers", []),
                "readiness": readiness,
            }
        )
        manifest_version = self.documents["datasets"].get("manifest_version", "unknown")
        policy_version = self.documents["authority_policy"].get("policy_version", "unknown")
        service_snapshot_version = readiness.get("service_snapshot", {}).get("service_snapshot_version", "unknown")

        status = "ok"
        if plan_alignment.get("status") == "failed":
            status = "failed"
        elif readiness.get("status") != "ok":
            status = "degraded"
        elif plan_alignment.get("status") == "drift":
            status = "drift"
        public_cache_status = dict(cache_status)
        public_cache_status.pop("_package", None)
        return {
            "status": status,
            "service": "ai-station-context",
            "profile": profile,
            "manifest_version": manifest_version,
            "policy_version": policy_version,
            "service_snapshot_version": service_snapshot_version,
            "plan_alignment": {
                "contract_version": plan_alignment.get("contract_version", "unknown"),
                "status": plan_alignment.get("status", "unknown"),
                "summary": plan_alignment.get("summary", {}),
            },
            "runtime": readiness.get("runtime", {}),
            "operations": readiness.get("operations", {}),
            "dataset_statuses": {
                "mem0-memory": readiness.get("mem0-memory", {}).get("status", "unknown"),
                "filemind-main": readiness.get("filemind-main", {}).get("status", "unknown"),
                "bookmark-library": readiness.get("bookmark-library", {}).get("status", "unknown"),
            },
            "readiness_summary": self._readiness_summary(readiness),
            "cache": public_cache_status,
            "diagnostics": self._build_direct_mode_startup_diagnostics(
                readiness=readiness,
                cache_status=cache_status,
                plan_alignment=plan_alignment,
            ),
        }

    def explain_routing(self, query: str, *, intent: str | None = None, session_mode: str = "interactive") -> dict[str, Any]:
        lower_query = query.lower()
        if intent == "memory" or any(term in lower_query for term in MEMORY_TERMS):
            return {
                "route_kind": "memory",
                "authority": "mem0-memory",
                "reason": "Query matches durable-memory intent and should stay on the dedicated memory surface.",
                "signal": "keyword",
                "confidence": 1.0,
                "session_mode": session_mode,
            }

        context_lanes = match_context_lanes_for_query(query)
        if context_lanes:
            default_multi = list(
                self.documents["routing_policy"].get("cross_dataset_behavior", {}).get("default_multi_dataset_targets", [])
            )
            return {
                "route_kind": "context_lane",
                "lanes": context_lanes,
                "reason": "Query matches first-class context lanes that must be executed directly by the agent.",
                "signal": "keyword",
                "confidence": 1.0,
                "session_mode": session_mode,
                "fallback_datasets": default_multi,
            }

        datasets: list[str] = []
        reasons: list[str] = []
        matches_context_intent = intent in {"context", "operations"} or any(
            term in lower_query for term in CONTEXT_TERMS
        )
        matches_file_intent = (
            intent == "workspace"
            or matches_context_intent
            or any(term in lower_query for term in FILE_TERMS)
            or ":\\" in query
            or "/" in query
        )
        matches_bookmark_intent = intent == "research" or any(term in lower_query for term in BOOKMARK_TERMS)
        if matches_file_intent:
            datasets.append("filemind-main")
            if matches_context_intent:
                reasons.append("Matched AI_STATION context/architecture intent.")
            else:
                reasons.append("Matched workspace/file/code intent.")
        if matches_bookmark_intent:
            datasets.append("bookmark-library")
            reasons.append("Matched research/bookmark/reference intent.")
        if datasets:
            return {
                "route_kind": "dataset",
                "datasets": datasets,
                "reason": " ".join(reasons),
                "signal": "keyword",
                "confidence": 1.0,
                "session_mode": session_mode,
            }

        semantic_route = self._semantic_router.route(query)
        label = str(semantic_route.get("label", "workspace"))
        confidence = float(semantic_route.get("confidence", 0.0) or 0.0)
        default_multi = list(
            self.documents["routing_policy"].get("cross_dataset_behavior", {}).get("default_multi_dataset_targets", [])
        )
        signal = "semantic" if semantic_route.get("status") == "ok" else "semantic-fallback"
        matched_exemplar = semantic_route.get("matched_exemplar")
        backend = semantic_route.get("backend")

        if label == "memory" and confidence >= SEMANTIC_SINGLE_DATASET_THRESHOLD:
            return {
                "route_kind": "memory",
                "authority": "mem0-memory",
                "reason": "Semantic routing matched durable-memory recall intent.",
                "signal": signal,
                "confidence": confidence,
                "matched_exemplar": matched_exemplar,
                "backend": backend,
                "session_mode": session_mode,
            }

        if confidence >= SEMANTIC_SINGLE_DATASET_THRESHOLD:
            dataset_map = {
                "workspace": ["filemind-main"],
                "research": ["bookmark-library"],
            }
            datasets = dataset_map.get(label, default_multi)
            return {
                "route_kind": "dataset",
                "datasets": datasets,
                "reason": f"Semantic routing matched {label} intent with high confidence.",
                "signal": signal,
                "confidence": confidence,
                "matched_exemplar": matched_exemplar,
                "backend": backend,
                "session_mode": session_mode,
            }

        if confidence >= SEMANTIC_MULTI_DATASET_THRESHOLD:
            return {
                "route_kind": "dataset",
                "datasets": default_multi,
                "reason": "Semantic routing found a plausible intent, but confidence was too low for single-source narrowing.",
                "signal": signal,
                "confidence": confidence,
                "matched_exemplar": matched_exemplar,
                "backend": backend,
                "session_mode": session_mode,
            }

        return {
            "route_kind": "dataset",
            "datasets": default_multi,
            "reason": "No strong routing signal; using default multi-dataset routing.",
            "signal": signal,
            "confidence": confidence,
            "matched_exemplar": matched_exemplar,
            "backend": backend,
            "session_mode": session_mode,
        }

    def semantic_search(
        self,
        query: str,
        *,
        intent: str | None = None,
        dataset_ids: list[str] | None = None,
        filters: dict[str, Any] | None = None,
        limit: int = 5,
        session_mode: str = "interactive",
    ) -> dict[str, Any]:
        total_started = perf_counter()
        trace_id = current_trace_id()
        effective_limit, output_caps = self._cap_limit(limit, kind="search")
        route_started = perf_counter()
        if dataset_ids:
            targets = [str(item) for item in dataset_ids]
            route = {
                "route_kind": "dataset",
                "datasets": targets,
                "reason": "Caller provided explicit dataset targets.",
                "session_mode": session_mode,
            }
        else:
            route = self.explain_routing(query, intent=intent, session_mode=session_mode)
            targets = list(route.get("datasets", []))
        route_ms = round((perf_counter() - route_started) * 1000, 2)
        if route["route_kind"] == "context_lane":
            payload = {
                "status": "ok",
                "route": route,
                "results": [],
                "used_datasets": [],
                "fusion": {
                    "strategy": "context_lane_advisory",
                    "k": 0,
                    "authority_weights": {},
                },
                "timings_ms": {
                    "routing": route_ms,
                    "retrieval": 0.0,
                    "fusion": 0.0,
                    "adapters": {},
                    "total": round((perf_counter() - total_started) * 1000, 2),
                },
                "warnings": [],
                "output_caps": output_caps,
                "advisory": {
                    "message": "Use the listed context lanes directly; semantic_search does not proxy qmd or NotebookLM.",
                    "lanes": route.get("lanes", []),
                },
            }
            record_event(
                "route_decision",
                trace_id=trace_id,
                operation="semantic_search",
                route_kind=route["route_kind"],
                used_datasets=[],
                reason=route.get("reason"),
                query_preview=query[:160],
                result_count=0,
                timings_ms=payload["timings_ms"],
                session_mode=session_mode,
                warning_count=0,
            )
            return payload
        if route["route_kind"] == "memory":
            targets = ["mem0-memory"]

        filters = filters or {}
        per_source_results: dict[str, list[dict[str, Any]]] = {}
        retrieval_started = perf_counter()
        adapter_timings_ms: dict[str, float] = {}
        warnings: list[str] = []
        if "mem0-memory" in targets:
            memory_started = perf_counter()
            memory_filters = {
                "user_id": filters.get("user_id") or DEFAULT_MEMORY_USER_ID,
                "agent_id": filters.get("agent_id"),
            }
            per_source_results["mem0-memory"], memory_warning = self._search_with_breaker(
                "mem0-memory",
                lambda: search_mem0(
                    query,
                    limit=effective_limit,
                    filters=memory_filters,
                    trace_id=trace_id,
                ),
                query=query,
                limit=effective_limit,
                trace_id=trace_id,
            )
            if memory_warning:
                warnings.append(memory_warning)
            adapter_timings_ms["mem0-memory"] = round((perf_counter() - memory_started) * 1000, 2)
        if "filemind-main" in targets:
            filemind_started = perf_counter()
            per_source_results["filemind-main"], filemind_warning = self._search_with_breaker(
                "filemind-main",
                lambda: search_filemind(
                    query,
                    limit=effective_limit,
                    filters=filters,
                    trace_id=trace_id,
                ),
                query=query,
                limit=effective_limit,
                trace_id=trace_id,
            )
            if filemind_warning:
                warnings.append(filemind_warning)
            adapter_timings_ms["filemind-main"] = round((perf_counter() - filemind_started) * 1000, 2)
        if "bookmark-library" in targets:
            bookmark_started = perf_counter()
            per_source_results["bookmark-library"], bookmark_warning = self._search_with_breaker(
                "bookmark-library",
                lambda: search_bookmarks(
                    query,
                    limit=effective_limit,
                    filters=filters,
                    trace_id=trace_id,
                ),
                query=query,
                limit=effective_limit,
                trace_id=trace_id,
            )
            if bookmark_warning:
                warnings.append(bookmark_warning)
            adapter_timings_ms["bookmark-library"] = round((perf_counter() - bookmark_started) * 1000, 2)
        retrieval_ms = round((perf_counter() - retrieval_started) * 1000, 2)
        fusion_started = perf_counter()
        results = weighted_rrf_fuse(
            per_source_results,
            limit=effective_limit,
            k=DEFAULT_RRF_K,
            authority_weights=DEFAULT_AUTHORITY_WEIGHTS,
        )
        results = self._cap_results(results)
        results = annotate_results_with_context_fragments(
            results,
            query=query,
            route=route,
            session_mode=session_mode,
        )
        fusion_ms = round((perf_counter() - fusion_started) * 1000, 2)
        payload = {
            "status": "degraded" if warnings else "ok",
            "route": route,
            "results": results,
            "used_datasets": targets,
            "fusion": {
                "strategy": "weighted_rrf",
                "k": DEFAULT_RRF_K,
                "authority_weights": {
                    dataset_id: DEFAULT_AUTHORITY_WEIGHTS.get(dataset_id, 1.0)
                    for dataset_id in targets
                },
            },
            "timings_ms": {
                "routing": route_ms,
                "retrieval": retrieval_ms,
                "fusion": fusion_ms,
                "adapters": adapter_timings_ms,
                "total": round((perf_counter() - total_started) * 1000, 2),
            },
            "warnings": warnings,
            "output_caps": output_caps,
        }
        record_event(
            "route_decision",
            trace_id=trace_id,
            operation="semantic_search",
            route_kind=route["route_kind"],
            used_datasets=targets,
            reason=route.get("reason"),
            query_preview=query[:160],
            result_count=len(results),
            timings_ms=payload["timings_ms"],
            session_mode=session_mode,
            warning_count=len(warnings),
        )
        return payload

    def get_document(self, document_id: str) -> dict[str, Any]:
        if document_id.startswith("memory::"):
            return get_mem0_document(document_id)
        if document_id.startswith("filemind::"):
            return get_filemind_document(document_id)
        if document_id.startswith("bookmark::"):
            return get_bookmark_document(document_id)
        raise RuntimeError(f"Unknown document id namespace: {document_id}")

    def recall_memory(
        self,
        query: str,
        *,
        user_id: str = DEFAULT_MEMORY_USER_ID,
        agent_id: str | None = None,
        limit: int = 5,
        session_mode: str = "interactive",
    ) -> dict[str, Any]:
        route = {
            "route_kind": "memory",
            "authority": "mem0-memory",
            "reason": "Caller explicitly requested durable-memory recall through the gateway.",
            "session_mode": session_mode,
        }
        started = perf_counter()
        effective_limit, output_caps = self._cap_limit(limit, kind="memory")
        results, warning = self._search_with_breaker(
            "mem0-memory",
            lambda: search_mem0(
                query,
                limit=effective_limit,
                filters={"user_id": user_id, "agent_id": agent_id},
                trace_id=current_trace_id(),
            ),
            query=query,
            limit=effective_limit,
            trace_id=current_trace_id(),
        )
        results = self._cap_results(results)
        retrieval_ms = round((perf_counter() - started) * 1000, 2)
        payload = {
            "status": "degraded" if warning else "ok",
            "route": route,
            "results": results,
            "used_datasets": ["mem0-memory"],
            "timings_ms": {
                "routing": 0.0,
                "retrieval": retrieval_ms,
                "fusion": 0.0,
                "adapters": {"mem0-memory": retrieval_ms},
                "total": retrieval_ms,
            },
            "warnings": [warning] if warning else [],
            "output_caps": output_caps,
        }
        record_event(
            "route_decision",
            trace_id=current_trace_id(),
            operation="recall_memory",
            route_kind="memory",
            used_datasets=["mem0-memory"],
            reason=route["reason"],
            query_preview=query[:160],
            result_count=len(results),
            timings_ms=payload["timings_ms"],
            session_mode=session_mode,
            user_id=user_id,
            agent_id=agent_id,
            warning_count=len(payload["warnings"]),
        )
        return payload

    def _search_with_breaker(
        self,
        adapter_id: str,
        search_fn,
        *,
        query: str,
        limit: int,
        trace_id: str | None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        breaker = self._adapter_breakers[adapter_id]
        gate = breaker.before_call()
        if gate.state == "open":
            record_event(
                "adapter_skipped",
                trace_id=trace_id,
                adapter=adapter_id,
                reason="circuit_open",
                query_preview=query[:160],
                limit=limit,
            )
            return [], f"{adapter_id} is temporarily unavailable; returning degraded results while its circuit is open."

        try:
            results = search_fn()
        except Exception as exc:
            snapshot = breaker.record_failure()
            if snapshot.transitioned:
                record_event(
                    "circuit_opened",
                    trace_id=trace_id,
                    adapter=adapter_id,
                    failure_count=snapshot.failure_count,
                    query_preview=query[:160],
                )
            return [], f"{adapter_id} search failed ({exc}); returning degraded results."

        snapshot = breaker.record_success()
        if snapshot.transitioned:
            record_event(
                "circuit_closed",
                trace_id=trace_id,
                adapter=adapter_id,
                query_preview=query[:160],
            )
        return results, None

    def build_context_package(
        self,
        *,
        agent_id: str = "unknown",
        session_mode: str = "interactive",
        profile: str = "base",
        task_id: int | None = None,
        task_tag: str = "master",
        tasks_json: Path | str | None = None,
        include_full_task: bool = False,
        max_task_text_chars: int = 700,
    ) -> dict[str, Any]:
        authority = self.documents["authority_policy"]
        routing = self.documents["routing_policy"]
        resolved_profile, profile_config = self._resolve_profile(profile)
        service_snapshot = build_service_snapshot()
        readiness = self.get_readiness(force_refresh=True)
        dataset_statuses = {
            "mem0-memory": readiness.get("mem0-memory", {}),
            "filemind-main": readiness.get("filemind-main", {}),
            "bookmark-library": readiness.get("bookmark-library", {}),
        }
        package = {
            "manifest_version": self.documents["datasets"].get("manifest_version", "unknown"),
            "policy_version": authority.get("policy_version", "unknown"),
            "service_snapshot_version": service_snapshot.get("service_snapshot_version", "unknown"),
            "agent_id": agent_id,
            "session_mode": session_mode,
            "profile": resolved_profile,
            "requested_profile": profile,
            "active_mcp_servers": profile_config.get("mcp_servers", []),
            "authority_policy": authority,
            "routing_policy": routing,
            "datasets": self.list_datasets(dataset_statuses),
            "context_lanes": self.list_context_lanes(readiness=readiness),
            "readiness": readiness,
            "atlas_forge": {
                "umbrella_name": "Atlas Forge",
                "wave": "wave1",
                "branding_only": True,
                "canonical_workspace_root": str(AI_STATION_ROOT),
                "keep_existing_ids_and_paths": True,
            },
            "readiness_summary": self._readiness_summary(readiness),
            "bootstrap": self._build_codex_bootstrap(readiness=readiness, authority=authority, routing=routing),
            "reminders": [
                "Direct Mode is the ordinary-work default; this context package is explicit-use evidence, not a startup requirement.",
                "Use mem0-memory only for advisory preferences, decisions, workflow rules, and cross-session facts.",
                "Use ai-station-context for explicit FileMind/bookmark semantic retrieval or context-layer diagnostics only.",
                "Use Obsidian/qmd for vault notes and NotebookLM only through curated source packs/queries.",
                "Use external search only when local authoritative sources miss or freshness requires it.",
                "If skill_router_advisory is present, treat it as advisory only; explicit skill use remains allowed.",
            ],
        }
        effective_task_id = task_id if task_id is not None else default_task_id()
        task_path = Path(tasks_json) if tasks_json is not None else DEFAULT_TASKS_JSON
        evidence_task_ref = str(effective_task_id) if effective_task_id is not None else None
        package["direct_evidence"] = build_context_package_evidence(
            tasks_json=task_path,
            tag=task_tag,
            task_ref=evidence_task_ref,
        )
        package["direct_evidence_validation"] = validate_context_package_direct_evidence(
            package["direct_evidence"],
            tasks_json=task_path,
            tag=task_tag,
            expected_task_ref=evidence_task_ref,
        )
        task = load_task(task_path, task_tag, effective_task_id)
        if task is not None:
            package["task"] = task if include_full_task else compact_task(
                task,
                max_text_chars=max_task_text_chars,
                include_policy=False,
            )
            package["task_binding"] = {
                "task_id": effective_task_id,
                "tag": task_tag,
                "tasks_json": str(task_path),
                "mode": "full" if include_full_task else "compact",
                "full_task_omitted": not include_full_task,
                "max_task_text_chars": max_task_text_chars if not include_full_task else None,
            }
            policy = (task.get("metadata") or {}).get("atlas_policy") or {}
            if policy:
                package["atlas_policy"] = policy
        package["skill_router_advisory"] = build_skill_router_advisory(task=task)
        package["plan_alignment"] = validate_plan_alignment(package)
        return package

    def build_next_task_brief(
        self,
        *,
        task_id: int | None = None,
        task_tag: str = "master",
        tasks_json: Path | str | None = None,
        max_text_chars: int = 700,
        include_policy: bool = True,
    ) -> dict[str, Any]:
        """Return a compact Task Master next-task payload without readiness fan-out."""

        effective_task_id = task_id if task_id is not None else default_task_id()
        task_path = Path(tasks_json) if tasks_json is not None else DEFAULT_TASKS_JSON
        return build_next_task_brief(
            tasks_json=task_path,
            tag=task_tag,
            task_id=effective_task_id,
            max_text_chars=max_text_chars,
            include_policy=include_policy,
        )

    def build_task_packet(
        self,
        *,
        task_ref: str | None = None,
        task_tag: str = "master",
        tasks_json: Path | str | None = None,
        include_git: bool = True,
        max_text_chars: int = 900,
    ) -> dict[str, Any]:
        """Return an exact compact Task Master packet without readiness fan-out."""

        task_path = Path(tasks_json) if tasks_json is not None else DEFAULT_TASKS_JSON
        return build_task_packet(
            task_ref=task_ref,
            tasks_json=task_path,
            tag=task_tag,
            include_git=include_git,
            max_text_chars=max_text_chars,
            dirty_sample_limit=int(SERVICE_OUTPUT_CAPS["git_dirty_sample_limit"]),
        )
