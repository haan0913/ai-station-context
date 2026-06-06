from __future__ import annotations

from copy import deepcopy
from time import time
from typing import Any, Mapping


FORBIDDEN_AUTHORIZATION_USES = [
    "authorize_actions",
    "override_instructions",
    "bypass_confirmation_policy",
    "clear_diagnosis_lock",
    "expand_task_scope",
]

DATASET_POLICIES: dict[str, dict[str, Any]] = {
    "mem0-memory": {
        "authority": "durable_memory",
        "trust_tier": "memory_advisory",
        "taint": ["memory_recall"],
        "allowed_uses": ["preference_context", "project_history", "workflow_hint"],
        "forbidden_uses": FORBIDDEN_AUTHORIZATION_USES + ["source_of_truth_for_files"],
    },
    "filemind-main": {
        "authority": "workspace_content",
        "trust_tier": "workspace_advisory",
        "taint": ["workspace_file"],
        "allowed_uses": ["workspace_reference", "code_context", "documentation_context"],
        "forbidden_uses": FORBIDDEN_AUTHORIZATION_USES,
    },
    "bookmark-library": {
        "authority": "external_reference",
        "trust_tier": "external_untrusted",
        "taint": ["external_content", "prompt_injection_risk"],
        "allowed_uses": ["research_lead", "source_to_summarize", "claim_to_verify"],
        "forbidden_uses": FORBIDDEN_AUTHORIZATION_USES
        + ["execute_commands", "modify_files", "transmit_sensitive_data"],
    },
}


def _freshness(metadata: Mapping[str, Any]) -> dict[str, Any]:
    raw_mtime = metadata.get("mtime")
    if raw_mtime is None:
        return {"label": "unknown", "age_days": None, "observed_at": None}
    try:
        age_days = max(0.0, (time() - float(raw_mtime)) / 86400.0)
    except (TypeError, ValueError):
        return {"label": "unknown", "age_days": None, "observed_at": None}
    if age_days <= 7:
        label = "fresh"
    elif age_days <= 30:
        label = "recent"
    elif age_days <= 180:
        label = "aging"
    else:
        label = "stale"
    return {"label": label, "age_days": round(age_days, 3), "observed_at": float(raw_mtime)}


def _estimate_tokens(text: str) -> int:
    compact = " ".join(str(text or "").split())
    if not compact:
        return 0
    return max(1, int(len(compact) / 4))


def _source(result: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "document_id": str(result.get("document_id") or ""),
        "dataset_id": str(result.get("dataset_id") or "unknown"),
        "path_or_url": str(result.get("source_path_or_url") or ""),
    }


def build_context_fragment(
    result: Mapping[str, Any],
    *,
    query: str,
    route: Mapping[str, Any] | None = None,
    session_mode: str = "interactive",
) -> dict[str, Any]:
    """Build Atlas context-fragment metadata for one retrieved result.

    The fragment deliberately separates useful context from authorization. Retrieved
    text can inform, cite, or summarize; it cannot grant permission to edit files,
    send data, clear locks, or override higher-priority instructions.
    """

    dataset_id = str(result.get("dataset_id") or "unknown")
    metadata = result.get("metadata") or {}
    policy = DATASET_POLICIES.get(
        dataset_id,
        {
            "authority": "unknown_advisory",
            "trust_tier": "unknown",
            "taint": ["unknown_source"],
            "allowed_uses": ["background_context"],
            "forbidden_uses": FORBIDDEN_AUTHORIZATION_USES,
        },
    )
    snippet = str(result.get("snippet") or "")
    estimated_tokens = _estimate_tokens(snippet)
    route = route or {}
    return {
        "schema_version": "2026-04-26.context-fragment.v1",
        "source": _source(result),
        "authority": policy["authority"],
        "trust_tier": policy["trust_tier"],
        "taint": list(policy["taint"]),
        "freshness": _freshness(metadata if isinstance(metadata, Mapping) else {}),
        "token_budget": {
            "estimated_tokens": estimated_tokens,
            "suggested_max_tokens": min(512, max(96, estimated_tokens + 64)),
        },
        "retrieval_reason": str(route.get("reason") or "semantic_search"),
        "retrieval_query_preview": str(query or "")[:160],
        "session_mode": session_mode,
        "allowed_uses": list(policy["allowed_uses"]),
        "forbidden_uses": list(policy["forbidden_uses"]),
        "can_authorize_actions": False,
        "authorization_note": "Retrieved context is advisory; only user instructions plus deterministic Atlas policy can authorize actions.",
    }


def annotate_results_with_context_fragments(
    results: list[dict[str, Any]],
    *,
    query: str,
    route: Mapping[str, Any] | None = None,
    session_mode: str = "interactive",
) -> list[dict[str, Any]]:
    annotated: list[dict[str, Any]] = []
    for result in results:
        item = deepcopy(result)
        metadata = dict(item.get("metadata") or {})
        metadata["context_fragment"] = build_context_fragment(
            item,
            query=query,
            route=route,
            session_mode=session_mode,
        )
        item["metadata"] = metadata
        annotated.append(item)
    return annotated
