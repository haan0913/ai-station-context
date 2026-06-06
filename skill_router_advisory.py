from __future__ import annotations

from collections import Counter
import sys
from typing import Any

from context_config import AI_STATION_ROOT
from task_binding import derive_task_prompt


SKILL_ROUTER_POLICY_PATH = AI_STATION_ROOT / "governance" / "skill_router" / "skill_activation_policy.json"
SKILL_ROUTER_CLI_PATH = AI_STATION_ROOT / "governance" / "skill_router" / "skill_activation_router.py"
SKILL_ROUTER_README_PATH = AI_STATION_ROOT / "governance" / "skill_router" / "README.md"

LOW_SIGNAL_STARTUP_REJECTION_REASONS = {
    "insufficient_distinctive_trigger_match",
    "low_confidence_startup_preview",
    "negative_context_startup_preview",
    "no_trigger_match",
}

MIN_INTERESTING_REJECTION_SCORE = 4

NEGATIVE_SKILL_CONTEXT_MARKERS = (
    "avoid",
    "do not",
    "don't",
    "exclude",
    "free of",
    "irrelevant",
    "no ",
    "not ",
    "suppress",
    "without",
)


def _route_prompt(prompt: str) -> dict[str, Any]:
    if str(AI_STATION_ROOT) not in sys.path:
        sys.path.insert(0, str(AI_STATION_ROOT))
    from governance.skill_router.skill_activation_router import (
        DEFAULT_SKILL_ROOTS,
        inventory,
        load_policy,
        route_skills,
    )

    policy = load_policy(SKILL_ROUTER_POLICY_PATH)
    skills = inventory(DEFAULT_SKILL_ROOTS, policy)
    return {
        "policy_version": policy.get("version"),
        "skill_count": len(skills),
        "route": route_skills(skills, prompt, policy),
    }


def _score(item: dict[str, Any]) -> int:
    try:
        return int(item.get("score", 0))
    except (TypeError, ValueError):
        return 0


def _skill_name_variants(name: object) -> list[str]:
    raw = str(name or "").strip().lower()
    if not raw:
        return []
    spaced = raw.replace("-", " ").replace("_", " ")
    variants = [raw]
    if spaced != raw:
        variants.append(spaced)
    return variants


def _has_negative_skill_context(prompt: str, name: object) -> bool:
    prompt_lower = prompt.lower()
    for variant in _skill_name_variants(name):
        start = 0
        while True:
            index = prompt_lower.find(variant, start)
            if index < 0:
                break
            window = prompt_lower[max(0, index - 90) : index + len(variant) + 50]
            if any(marker in window for marker in NEGATIVE_SKILL_CONTEXT_MARKERS):
                return True
            start = index + len(variant)
    return False


def _interesting_rejections(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    interesting: list[dict[str, Any]] = []
    for item in records:
        reason = str(item.get("reason", "unknown"))
        if reason in LOW_SIGNAL_STARTUP_REJECTION_REASONS:
            continue
        if _score(item) < MIN_INTERESTING_REJECTION_SCORE and reason in {
            "implicit_activation_disabled",
            "quarantined_candidate",
        }:
            continue
        interesting.append(item)
    return interesting[:8]


def _reload_requirements() -> dict[str, str]:
    return {
        "startup_refresh": "Start a fresh session or rerun ensure_context_ready.py / get_context_package after task text changes.",
        "skill_files": "Codex detects skill changes automatically; if an update does not appear, restart Codex.",
        "skill_installs": "Codex detects newly installed skills automatically; if a new skill does not appear, restart Codex.",
        "config_toggles": "Restart Codex after changing ~/.codex/config.toml skill configuration.",
    }


def _surface_selected(
    records: list[dict[str, Any]],
    *,
    prompt: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    surfaced: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    for item in records:
        score = _score(item)
        reasons = {str(reason) for reason in item.get("reasons", [])}
        matched_terms = [str(term) for term in item.get("matched_terms", [])]
        if _has_negative_skill_context(prompt, item.get("name")) and "explicit skill mention" not in reasons:
            suppressed.append(
                {
                    "name": item.get("name"),
                    "reason": "negative_context_startup_preview",
                    "score": score,
                    "matched_terms": matched_terms,
                }
            )
            continue
        strong_match = (
            "explicit skill mention" in reasons
            or "skill name matches prompt" in reasons
            or any(" " in term for term in matched_terms)
            or score >= 6
        )
        if strong_match:
            surfaced.append(item)
            continue
        suppressed.append(
            {
                "name": item.get("name"),
                "reason": "low_confidence_startup_preview",
                "score": score,
                "matched_terms": matched_terms,
            }
        )
    return surfaced, suppressed


def build_skill_router_advisory(
    *,
    task: dict[str, Any] | None = None,
    prompt: str | None = None,
) -> dict[str, Any]:
    """Build an advisory-only startup summary from the skill router."""

    effective_prompt = (prompt or "").strip()
    prompt_source = "explicit_prompt" if effective_prompt else None
    if not effective_prompt:
        effective_prompt = derive_task_prompt(task)
        if effective_prompt:
            prompt_source = "active_task"
    if not effective_prompt:
        return {
            "status": "idle",
            "mode": "advisory",
            "advisory_only": True,
            "reason": "no_active_task_or_prompt",
            "guidance": (
                "No active task was bound for startup routing. Use the skill "
                "router CLI with route --prompt for ad hoc recommendations."
            ),
            "commands": {
                "route_prompt": f'python {SKILL_ROUTER_CLI_PATH} route --prompt "<task text>" --json',
            },
            "reload_requirements": _reload_requirements(),
        }

    try:
        routed = _route_prompt(effective_prompt)
    except Exception as exc:
        return {
            "status": "unavailable",
            "mode": "advisory",
            "advisory_only": True,
            "reason": "router_failed",
            "error": str(exc),
            "guidance": (
                "Startup routing fell back cleanly. Agents may continue without "
                "skill-router advice and can still run the router CLI manually."
            ),
            "commands": {
                "route_prompt": f'python {SKILL_ROUTER_CLI_PATH} route --prompt "<task text>" --json',
            },
        }

    route = routed["route"]
    raw_selected = route.get("selected", [])
    selected, suppressed_selected = _surface_selected(raw_selected, prompt=effective_prompt)
    rejections = route.get("not_selected", [])
    rejection_counts = Counter(str(item.get("reason", "unknown")) for item in rejections)
    return {
        "status": "ok",
        "mode": "advisory",
        "advisory_only": True,
        "prompt_source": prompt_source,
        "prompt_preview": effective_prompt[:400],
        "task": {
            "id": task.get("id") if isinstance(task, dict) else None,
            "title": task.get("title") if isinstance(task, dict) else None,
        },
        "router_artifacts": {
            "policy_path": str(SKILL_ROUTER_POLICY_PATH),
            "cli_path": str(SKILL_ROUTER_CLI_PATH),
            "readme_path": str(SKILL_ROUTER_README_PATH),
            "policy_version": routed.get("policy_version"),
            "skill_count": routed.get("skill_count"),
        },
        "selection_summary": {
            "raw_selected_count": len(raw_selected),
            "startup_preview_selected_count": len(selected),
            "suppressed_low_confidence_count": len(suppressed_selected),
        },
        "selected": selected,
        "rejected": _interesting_rejections([*suppressed_selected, *rejections]),
        "rejection_summary": {
            "total": len(rejections),
            "by_reason": dict(sorted(rejection_counts.items())),
        },
        "budget": route.get("budget", {}),
        "escalation": route.get("escalation", {}),
        "override_rule": (
            "Recommendations are advisory only. Agents may still explicitly "
            "invoke or inspect other skills when the task needs them; do not "
            "auto-disable skills or mutate skill config from this startup hint."
        ),
        "commands": {
            "route_prompt": f'python {SKILL_ROUTER_CLI_PATH} route --prompt "<task text>" --json',
            "route_prompt_with_override": (
                f"python {SKILL_ROUTER_CLI_PATH} route --prompt "
                '"<task text>" --allow-budget-override --json'
            ),
        },
        "reload_requirements": _reload_requirements(),
    }


def format_skill_router_advisory_summary(advisory: dict[str, Any] | None) -> str:
    """Render one compact startup line for SessionStart stdout."""

    if not isinstance(advisory, dict):
        return ""
    status = str(advisory.get("status", "unknown"))
    if status == "idle":
        return "Skill router advisory: idle (no active task bound); use route --prompt for ad hoc recommendations."
    if status != "ok":
        reason = advisory.get("reason") or status
        return f"Skill router advisory: unavailable ({reason}); agents may proceed without it."

    selected = advisory.get("selected", [])
    rejected = advisory.get("rejected", [])

    def _selected_label(item: dict[str, Any]) -> str:
        name = str(item.get("name", "unknown"))
        matched = item.get("matched_terms") or []
        if matched:
            return f"{name}[{', '.join(str(term) for term in matched[:2])}]"
        if "explicit skill mention" in (item.get("reasons") or []):
            return f"{name}[explicit]"
        return name

    selected_text = ", ".join(_selected_label(item) for item in selected[:3]) or "none"
    rejected_text = ", ".join(
        f"{item.get('name', 'unknown')}[{item.get('reason', 'unknown')}]"
        for item in rejected[:3]
    ) or "none"
    refresh = "fresh session/rerun ensure_context_ready"
    return (
        "Skill router advisory only: "
        f"selected={selected_text}; "
        f"rejected={rejected_text}; "
        "explicit override allowed; "
        f"refresh={refresh}; "
        "restart only if skill or config changes do not appear."
    )
