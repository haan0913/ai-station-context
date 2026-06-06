from __future__ import annotations

import csv
import json
import math
import re
import subprocess
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from time import time
from typing import Any


DEFAULT_TASKS_JSON = Path("C:/AI_STATION/.taskmaster/tasks/tasks.json")
ACTIVE_TASK_FILE = Path("C:/AI_STATION/.ai_station/active_task.txt")
ACTIVE_TASK_JSON = Path("C:/AI_STATION/.ai_station/active_task.json")
AI_STATION_ROOT = Path("C:/AI_STATION")
NEXT_TASK_BRIEF_SCHEMA_VERSION = "2026-04-22.next-task-brief.v1"
TASK_PACKET_SCHEMA_VERSION = "2026-04-30.task-packet.v1"
DIRECT_EVIDENCE_SCHEMA_VERSION = "2026-05-18.context-package-direct-evidence.v1"
TEXT_FIELD_LIMIT = 900
ROW_FIELD_LIMIT = 360
DIRTY_SAMPLE_LIMIT = 12
PACKAGE_EVIDENCE_MAX_AGE_SECONDS = 300

CLUSTER_ROOT_CANDIDATES = (
    AI_STATION_ROOT
    / "hub"
    / "notes"
    / "obsidian-vault"
    / "00_Raw"
    / "imports"
    / "bookmark_intelligence"
    / "manual_tweet_synthesis_2026-04-26"
    / "cluster_research",
    AI_STATION_ROOT
    / "hub"
    / "docs"
    / "research"
    / "manual_tweet_synthesis_2026-04-26"
    / "cluster_research",
)
QUEUE_CSV = "RESEARCH_CLUSTER_QUEUE.csv"
SIGNAL_CSV = "RESEARCH_SIGNAL_INDEX.csv"
DEDUPE_CSV = "DEDUPED_SIGNAL_GROUPS.csv"

_READY_STATUSES = {"pending", "in-progress"}
_DONE_STATUSES = {"done", "completed"}
_STATUS_RANK = {
    "in-progress": 0,
    "pending": 1,
}
_PRIORITY_RANK = {
    "critical": 0,
    "high": 1,
    "medium": 2,
    "low": 3,
}


@dataclass(frozen=True)
class TaskRef:
    parent_id: int
    subtask_id: int | None = None

    @property
    def full_id(self) -> str:
        if self.subtask_id is None:
            return str(self.parent_id)
        return f"{self.parent_id}.{self.subtask_id}"


def default_task_id() -> int | None:
    """Return the active Task Master id from `.ai_station/active_task.txt`."""

    if not ACTIVE_TASK_FILE.exists():
        return None
    try:
        raw = ACTIVE_TASK_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    return normalize_task_id(raw.splitlines()[0])


def parse_task_ref(value: object) -> TaskRef | None:
    """Return an exact parent/subtask Task Master reference.

    Unlike `normalize_task_id`, this preserves dotted subtask ids such as
    `156.11` so startup can request one compact packet instead of dumping a
    full parent task body plus all subtasks.
    """

    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip().lstrip("\ufeff")
    if not text:
        return None
    match = re.fullmatch(r"([1-9][0-9]*)(?:\.([1-9][0-9]*))?", text)
    if not match:
        return None
    return TaskRef(
        parent_id=int(match.group(1)),
        subtask_id=int(match.group(2)) if match.group(2) else None,
    )


def default_task_ref(
    *,
    active_task_json: Path = ACTIVE_TASK_JSON,
    active_task_file: Path = ACTIVE_TASK_FILE,
) -> TaskRef | None:
    """Return the exact active task/subtask if available."""

    if active_task_json.exists():
        try:
            payload = json.loads(active_task_json.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            payload = None
        if isinstance(payload, dict):
            candidates: list[object] = [
                payload.get("task_id"),
                payload.get("task_ref"),
                payload.get("task"),
                payload.get("id"),
            ]
            task_obj = payload.get("task")
            if isinstance(task_obj, dict):
                candidates.insert(0, task_obj.get("id"))
            for candidate in candidates:
                ref = parse_task_ref(candidate)
                if ref is not None:
                    return ref

    if active_task_file.exists():
        try:
            raw = active_task_file.read_text(encoding="utf-8-sig").splitlines()[0].strip()
        except (IndexError, OSError):
            raw = ""
        return parse_task_ref(raw)
    return None


def normalize_task_id(value: object) -> int | None:
    """Return a positive numeric Task Master id for ints or integer-like strings."""

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        text = value.strip().lstrip("\ufeff")
        if not text:
            return None
        try:
            task_id = int(text)
        except ValueError:
            return None
        return task_id if task_id > 0 else None
    return None


def load_task(
    tasks_json: Path = DEFAULT_TASKS_JSON,
    tag: str = "master",
    task_id: int | None = None,
) -> dict[str, Any] | None:
    """Return the task dict for `task_id` under `tag`, or None if not found."""

    if task_id is None or not tasks_json.exists():
        return None
    try:
        data = json.loads(tasks_json.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    tag_data = data.get(tag) if isinstance(data, dict) else None
    if not isinstance(tag_data, dict):
        return None
    for task in tag_data.get("tasks") or []:
        if isinstance(task, dict) and normalize_task_id(task.get("id")) == task_id:
            return task
    return None


def load_tasks(tasks_json: Path = DEFAULT_TASKS_JSON, tag: str = "master") -> list[dict[str, Any]]:
    """Return Task Master tasks for `tag` without invoking the verbose CLI."""

    if not tasks_json.exists():
        return []
    try:
        data = json.loads(tasks_json.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    tag_data = data.get(tag) if isinstance(data, dict) else None
    if not isinstance(tag_data, dict):
        return []
    return [task for task in tag_data.get("tasks") or [] if isinstance(task, dict)]


def _normalized_status(task: dict[str, Any]) -> str:
    return str(task.get("status") or "").strip().lower()


def _priority_rank(task: dict[str, Any]) -> int:
    priority = str(task.get("priority") or "").strip().lower()
    return _PRIORITY_RANK.get(priority, 99)


def _task_sort_key(task: dict[str, Any]) -> tuple[int, int, int]:
    task_id = normalize_task_id(task.get("id"))
    return (
        _STATUS_RANK.get(_normalized_status(task), 99),
        _priority_rank(task),
        task_id if task_id is not None else 10**9,
    )


def _task_lookup(tasks: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    lookup: dict[int, dict[str, Any]] = {}
    for task in tasks:
        task_id = normalize_task_id(task.get("id"))
        if task_id is not None:
            lookup[task_id] = task
    return lookup


def _dependency_report(task: dict[str, Any], tasks_by_id: dict[int, dict[str, Any]]) -> dict[str, Any]:
    unresolved: list[int] = []
    invalid: list[str] = []
    for raw_dep in task.get("dependencies") or []:
        dep_id = normalize_task_id(raw_dep)
        if dep_id is None:
            invalid.append(str(raw_dep))
            continue
        dep_task = tasks_by_id.get(dep_id)
        if dep_task is None:
            invalid.append(str(raw_dep))
            continue
        if _normalized_status(dep_task) not in _DONE_STATUSES:
            unresolved.append(dep_id)
    return {
        "satisfied": not unresolved and not invalid,
        "unresolved": unresolved,
        "invalid": invalid,
    }


def select_next_task(tasks: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Select the next ready Task Master item using a compact local algorithm.

    The fast path intentionally avoids `task-master next` because its rich table
    output is useful for humans but expensive for agents during a fresh-session
    queue lookup. The ordering mirrors the observed Task Master behavior that
    resumes in-progress work first, then chooses ready pending work by priority
    and numeric id.
    """

    tasks_by_id = _task_lookup(tasks)
    ready: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    invalid_dependency_refs: list[dict[str, Any]] = []

    for task in tasks:
        status = _normalized_status(task)
        if status not in _READY_STATUSES:
            continue
        dependency_report = _dependency_report(task, tasks_by_id)
        if dependency_report["satisfied"]:
            ready.append(task)
            continue
        blocked.append(
            {
                "id": task.get("id"),
                "unresolved": dependency_report["unresolved"],
                "invalid": dependency_report["invalid"],
            }
        )
        if dependency_report["invalid"]:
            invalid_dependency_refs.append(
                {
                    "id": task.get("id"),
                    "dependencies": dependency_report["invalid"],
                }
            )

    ready.sort(key=_task_sort_key)
    diagnostics = {
        "total_tasks": len(tasks),
        "ready_candidates": len(ready),
        "blocked_candidates": len(blocked),
        "invalid_dependency_refs": len(invalid_dependency_refs),
        "invalid_dependency_examples": invalid_dependency_refs[:5],
    }
    return (ready[0] if ready else None), diagnostics


def _compact_text(value: object, max_chars: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    if not text:
        return None
    if len(text) <= max_chars:
        return text
    return text[: max(0, max_chars - 1)].rstrip() + "…"


def _compact_atlas_policy(task: dict[str, Any], *, include_policy: bool) -> dict[str, Any] | None:
    if not include_policy:
        return None
    metadata = task.get("metadata")
    policy = metadata.get("atlas_policy") if isinstance(metadata, dict) else None
    if not isinstance(policy, dict):
        return None
    compact: dict[str, Any] = {}
    for key in ("version", "scope", "acceptance", "diagnosis", "blast_radius", "rollback"):
        if key in policy:
            compact[key] = policy[key]
    return compact or None


def compact_task(
    task: dict[str, Any] | None,
    *,
    max_text_chars: int = 700,
    include_policy: bool = True,
) -> dict[str, Any] | None:
    """Return the minimum task fields useful for a fresh-session next lookup."""

    if task is None:
        return None
    compact: dict[str, Any] = {
        "id": task.get("id"),
        "title": task.get("title"),
        "status": task.get("status"),
        "priority": task.get("priority"),
        "dependencies": task.get("dependencies") or [],
    }
    for key in ("description", "details", "testStrategy"):
        text = _compact_text(task.get(key), max_text_chars)
        if text:
            compact[key] = text
    subtasks = task.get("subtasks")
    if isinstance(subtasks, list) and subtasks:
        compact["subtask_count"] = len(subtasks)
    updated_at = task.get("updatedAt")
    if updated_at:
        compact["updatedAt"] = updated_at
    atlas_policy = _compact_atlas_policy(task, include_policy=include_policy)
    if atlas_policy:
        compact["atlas_policy"] = atlas_policy
    return compact


def _find_task_ref(tasks: list[dict[str, Any]], ref: TaskRef) -> tuple[dict[str, Any], dict[str, Any] | None]:
    parent = next((task for task in tasks if normalize_task_id(task.get("id")) == ref.parent_id), None)
    if not isinstance(parent, dict):
        raise KeyError(f"Parent task {ref.parent_id} not found")
    if ref.subtask_id is None:
        return parent, None
    subtasks = parent.get("subtasks") or []
    if not isinstance(subtasks, list):
        raise KeyError(f"Parent task {ref.parent_id} has no subtask list")
    subtask = next(
        (
            item
            for item in subtasks
            if isinstance(item, dict) and normalize_task_id(item.get("id")) == ref.subtask_id
        ),
        None,
    )
    if not isinstance(subtask, dict):
        raise KeyError(f"Subtask {ref.full_id} not found")
    return parent, subtask


def _atlas_scope(parent: dict[str, Any]) -> dict[str, list[str]]:
    policy = (parent.get("metadata") or {}).get("atlas_policy") or {}
    scope = policy.get("scope") if isinstance(policy, dict) else None
    if not isinstance(scope, dict):
        return {"allowed_files": [], "forbidden_paths": []}
    return {
        "allowed_files": [str(item) for item in (scope.get("allowed_files") or [])],
        "forbidden_paths": [str(item) for item in (scope.get("forbidden_paths") or [])],
    }


def _infer_mode(parent: dict[str, Any], task: dict[str, Any]) -> str:
    text = " ".join(
        str(value or "")
        for value in (
            task.get("title"),
            task.get("description"),
            task.get("details"),
            task.get("testStrategy"),
            parent.get("title"),
        )
    ).lower()
    if "research cluster" in text or "dossier" in text or ("deep-research" in text and "implementation" in text):
        return "research_only"
    if any(term in text for term in ("failing", "stack trace", "regression", "bug", "debug", "diagnosis")):
        return "debugging"
    if any(term in text for term in ("architecture discovery", "repo map", "module map", "system map")):
        return "architecture_discovery"
    if any(term in text for term in ("verify", "acceptance", "validate", "test only")):
        return "verification"
    return "implementation"


def _extract_research_cluster_id(task: dict[str, Any]) -> str | None:
    text = " ".join(str(task.get(key) or "") for key in ("title", "description", "details", "testStrategy"))
    match = re.search(r"\bRC-\d{4}\b", text)
    return match.group(0) if match else None


def _first_existing_cluster_root(root: Path) -> Path | None:
    candidates: list[Path] = []
    for candidate in CLUSTER_ROOT_CANDIDATES:
        candidates.append(candidate if candidate.is_absolute() else root / candidate)
    return next((candidate for candidate in candidates if candidate.exists()), None)


def _compact_row(row: dict[str, str], columns: list[str] | None = None) -> dict[str, str]:
    columns = columns or list(row.keys())
    compact: dict[str, str] = {}
    for column in columns:
        value = str(row.get(column, "") or "")
        if len(value) > ROW_FIELD_LIMIT:
            value = value[: ROW_FIELD_LIMIT - 1].rstrip() + "…"
        compact[column] = value
    return compact


def _read_matching_rows(path: Path, cluster_id: str, columns: list[str] | None = None) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        return [
            _compact_row(row, columns)
            for row in reader
            if row.get("research_cluster_id") == cluster_id
        ]


def _research_rows(root: Path, task: dict[str, Any]) -> dict[str, Any] | None:
    cluster_id = _extract_research_cluster_id(task)
    cluster_root = _first_existing_cluster_root(root)
    if not cluster_id or cluster_root is None:
        return None

    queue_path = cluster_root / QUEUE_CSV
    signal_path = cluster_root / SIGNAL_CSV
    dedupe_path = cluster_root / DEDUPE_CSV
    queue_columns = [
        "research_cluster_id",
        "research_title",
        "cluster_type",
        "broad_cluster_id",
        "broad_cluster_label",
        "row_count",
        "top_terms",
        "representative_value_ids",
        "representative_titles",
        "source_url_sample",
        "status",
        "implementation_gate",
        "required_research_outputs",
        "taskmaster_subtask_id",
        "dossier_path",
        "verified_summary",
    ]
    signal_columns = [
        "research_cluster_id",
        "value_id",
        "encyclopedia_id",
        "title",
        "primary_lane",
        "next_action",
        "promotion_bucket",
        "commercial_priority",
        "usefulness_score",
        "source_status",
        "risk_status",
        "license_status",
        "benchmark_status",
        "claim_text",
        "primary_source_urls",
    ]
    dedupe_columns = [
        "signal_group_id",
        "research_cluster_id",
        "row_count",
        "value_ids",
        "representative_title",
        "representative_claim",
        "source_url_sample",
        "trace_sample",
    ]
    included = [queue_path, signal_path, dedupe_path]
    return {
        "cluster_id": cluster_id,
        "cluster_root": str(cluster_root),
        "queue_rows": _read_matching_rows(queue_path, cluster_id, queue_columns) if queue_path.exists() else [],
        "signal_rows": _read_matching_rows(signal_path, cluster_id, signal_columns) if signal_path.exists() else [],
        "dedupe_rows": _read_matching_rows(dedupe_path, cluster_id, dedupe_columns) if dedupe_path.exists() else [],
        "included_files": [str(path) for path in included if path.exists()],
    }


def _normalize_repo_path(path: str, root: Path) -> str:
    text = path.strip().strip('"').replace("\\", "/")
    if len(text) >= 2 and text[1] == ":":
        try:
            text = Path(text).resolve().relative_to(root.resolve()).as_posix()
        except (OSError, ValueError):
            pass
    if text.startswith("./"):
        return text[2:]
    return text


def _matches_prefix(path: str, prefix: str, root: Path) -> bool:
    needle = _normalize_repo_path(path, root)
    raw_prefix = _normalize_repo_path(prefix, root).rstrip("*")
    if not raw_prefix:
        return False
    if raw_prefix.endswith("/"):
        return needle.startswith(raw_prefix)
    return needle == raw_prefix or needle.startswith(raw_prefix + "/")


def _git_status_entries(root: Path) -> list[dict[str, str]]:
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain=v1", "-z", "--untracked-files=all"],
            check=False,
            capture_output=True,
        )
    except OSError as exc:
        return [{"status": "!!", "path": f"<git unavailable: {exc}>"}]
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or b"").decode("utf-8", errors="replace")[:240]
        return [{"status": "!!", "path": f"<git status failed: {detail}>"}]
    parts = completed.stdout.decode("utf-8", errors="surrogateescape").split("\0")
    entries: list[dict[str, str]] = []
    index = 0
    while index < len(parts):
        item = parts[index]
        index += 1
        if not item:
            continue
        status = item[:2]
        path = item[3:] if len(item) > 3 else item
        entries.append({"status": status, "path": _normalize_repo_path(path, root)})
        if status and status[0] in {"R", "C"} and index < len(parts) and parts[index]:
            index += 1
    return entries


def _utc_iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _path_evidence(path: Path) -> dict[str, Any]:
    try:
        stat = path.stat()
    except OSError:
        return {
            "path": str(path),
            "exists": False,
            "size_bytes": None,
            "mtime_utc": None,
        }
    return {
        "path": str(path),
        "exists": True,
        "size_bytes": stat.st_size,
        "mtime_utc": _utc_iso(stat.st_mtime),
    }


def _same_path_text(left: object, right: object) -> bool:
    if left is None or right is None:
        return left == right
    try:
        return Path(str(left)).resolve() == Path(str(right)).resolve()
    except OSError:
        return str(left).replace("\\", "/").rstrip("/").lower() == str(right).replace("\\", "/").rstrip("/").lower()


def _run_git(root: Path, *args: str) -> dict[str, Any]:
    command = ["git", "-C", str(root), *args]
    try:
        completed = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        return {
            "ok": False,
            "command": " ".join(command),
            "exit_code": None,
            "stdout": "",
            "stderr": str(exc),
        }
    return {
        "ok": completed.returncode == 0,
        "command": " ".join(command),
        "exit_code": completed.returncode,
        "stdout": completed.stdout.strip(),
        "stderr": completed.stderr.strip(),
    }


def _selected_repo_root(root: Path) -> tuple[Path, dict[str, Any]]:
    probe = _run_git(root, "rev-parse", "--show-toplevel")
    if probe["ok"] and probe["stdout"]:
        return Path(str(probe["stdout"])).resolve(), probe
    return root.resolve(), probe


def _git_direct_evidence(root: Path, *, sample_limit: int = DIRTY_SAMPLE_LIMIT) -> dict[str, Any]:
    selected_root, root_probe = _selected_repo_root(root)
    entries = _git_status_entries(selected_root)
    branch_probe = _run_git(selected_root, "branch", "--show-current")
    head_probe = _run_git(selected_root, "rev-parse", "--verify", "HEAD")
    status_counts = dict(Counter(entry["status"] for entry in entries))
    return {
        "selected_repo_root": str(selected_root),
        "root_probe": {
            "ok": root_probe.get("ok"),
            "command": root_probe.get("command"),
            "exit_code": root_probe.get("exit_code"),
        },
        "branch": branch_probe.get("stdout") if branch_probe.get("ok") else None,
        "head": head_probe.get("stdout") if head_probe.get("ok") else None,
        "dirty_count": len(entries),
        "status_counts": status_counts,
        "dirty_samples": entries[:sample_limit],
        "sample_limit": sample_limit,
        "commands": {
            "status": f"git -C {selected_root} status --porcelain=v1 -z --untracked-files=all",
            "root": root_probe.get("command"),
            "branch": branch_probe.get("command"),
            "head": head_probe.get("command"),
        },
    }


def _active_task_marker_evidence(active_task_file: Path) -> dict[str, Any]:
    evidence = _path_evidence(active_task_file)
    if not evidence["exists"]:
        evidence.update(
            {
                "byte_length": 0,
                "has_utf8_bom": False,
                "raw_text": "",
                "task_ref": None,
            }
        )
        return evidence
    try:
        raw_bytes = active_task_file.read_bytes()
    except OSError:
        evidence.update(
            {
                "byte_length": None,
                "has_utf8_bom": None,
                "raw_text": None,
                "task_ref": None,
            }
        )
        return evidence
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    first_line = text.splitlines()[0].strip() if text.splitlines() else text.strip()
    ref = parse_task_ref(first_line)
    evidence.update(
        {
            "byte_length": len(raw_bytes),
            "has_utf8_bom": raw_bytes.startswith(b"\xef\xbb\xbf"),
            "raw_text": first_line,
            "task_ref": ref.full_id if ref else None,
        }
    )
    return evidence


def _task_source_evidence(
    *,
    tasks_json: Path,
    tag: str,
    ref: TaskRef | None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "source": "taskmaster.tasks_json",
        "tag": tag,
        "task_ref": ref.full_id if ref else None,
        "tasks_json": _path_evidence(tasks_json),
        "parent": None,
        "task": None,
    }
    if ref is None or not payload["tasks_json"]["exists"]:
        return payload
    try:
        tasks = load_tasks(tasks_json=tasks_json, tag=tag)
        parent, subtask = _find_task_ref(tasks, ref)
    except (KeyError, OSError):
        return payload
    selected = subtask or parent
    payload["parent"] = {
        "id": parent.get("id"),
        "status": parent.get("status"),
        "updatedAt": parent.get("updatedAt"),
    }
    payload["task"] = {
        "id": selected.get("id"),
        "status": selected.get("status"),
        "updatedAt": selected.get("updatedAt"),
    }
    return payload


def build_context_package_evidence(
    *,
    root: Path = AI_STATION_ROOT,
    tasks_json: Path = DEFAULT_TASKS_JSON,
    tag: str = "master",
    active_task_file: Path = ACTIVE_TASK_FILE,
    task_ref: str | int | None = None,
    include_git: bool = True,
    max_age_seconds: int = PACKAGE_EVIDENCE_MAX_AGE_SECONDS,
) -> dict[str, Any]:
    """Return direct, re-checkable evidence for context-package claims.

    This is intentionally filesystem/Git/Task-Master based. It does not treat
    ai-station-context package output as its own source of truth.
    """

    created_at_epoch = time()
    active_task = _active_task_marker_evidence(active_task_file)
    parsed_ref = parse_task_ref(task_ref) if task_ref is not None else parse_task_ref(active_task.get("task_ref"))
    task_source = _task_source_evidence(tasks_json=tasks_json, tag=tag, ref=parsed_ref)
    git = _git_direct_evidence(root) if include_git else {"status": "skipped", "reason": "include_git=false"}
    selected_repo_root = git.get("selected_repo_root") if include_git else str(root.resolve())
    return {
        "schema_version": DIRECT_EVIDENCE_SCHEMA_VERSION,
        "created_at_utc": _utc_iso(created_at_epoch),
        "created_at_epoch": created_at_epoch,
        "freshness": {
            "max_age_seconds": max_age_seconds,
            "status": "fresh_at_creation",
        },
        "selected_repo_root": selected_repo_root,
        "active_task_marker": active_task,
        "task_binding": {
            "task_ref": parsed_ref.full_id if parsed_ref else None,
            "task_id": parsed_ref.parent_id if parsed_ref else None,
            "subtask_id": parsed_ref.subtask_id if parsed_ref else None,
            "source": "explicit_task_ref" if task_ref is not None else "active_task_marker",
        },
        "task_packet_source": task_source,
        "git": git,
        "evidence_sources": [
            {
                "kind": "active_task_marker",
                "path": str(active_task_file),
                "mtime_utc": active_task.get("mtime_utc"),
            },
            {
                "kind": "taskmaster_tasks_json",
                "path": str(tasks_json),
                "mtime_utc": task_source.get("tasks_json", {}).get("mtime_utc"),
            },
            {
                "kind": "git_status",
                "path": str(selected_repo_root),
                "command": git.get("commands", {}).get("status") if isinstance(git, dict) else None,
            },
        ],
        "direct_mode_contract": {
            "ordinary_startup_default": "Direct Mode",
            "context_package_required_for_ordinary_startup": False,
            "get_context_package_required_for_ordinary_startup": False,
            "ai_station_context_readiness_required_for_ordinary_startup": False,
            "filemind_readiness_required_for_ordinary_startup": False,
            "bookmark_semantic_retrieval_required_for_ordinary_startup": False,
            "semantic_retrieval_required_for_ordinary_startup": False,
            "extended_stack_health_required_for_ordinary_startup": False,
            "ordinary_startup_fallback": "filesystem_git_taskmaster_core_health_direct_evidence",
            "authority": "filesystem_git_taskmaster_direct_evidence",
        },
    }


def _extract_evidence(package_or_evidence: dict[str, Any]) -> dict[str, Any]:
    evidence = package_or_evidence.get("direct_evidence")
    if isinstance(evidence, dict):
        return evidence
    evidence = package_or_evidence.get("package_evidence")
    if isinstance(evidence, dict):
        return evidence
    return package_or_evidence


def validate_context_package_direct_evidence(
    package_or_evidence: dict[str, Any],
    *,
    root: Path = AI_STATION_ROOT,
    tasks_json: Path = DEFAULT_TASKS_JSON,
    tag: str = "master",
    active_task_file: Path = ACTIVE_TASK_FILE,
    expected_task_ref: str | int | None = None,
    include_git: bool = True,
    max_age_seconds: int = PACKAGE_EVIDENCE_MAX_AGE_SECONDS,
) -> dict[str, Any]:
    """Compare package evidence to live filesystem, Git, and Task Master state."""

    evidence = _extract_evidence(package_or_evidence)
    current = build_context_package_evidence(
        root=root,
        tasks_json=tasks_json,
        tag=tag,
        active_task_file=active_task_file,
        task_ref=expected_task_ref,
        include_git=include_git,
        max_age_seconds=max_age_seconds,
    )
    errors: list[dict[str, Any]] = []

    created_at_epoch = evidence.get("created_at_epoch")
    if not isinstance(created_at_epoch, (int, float)):
        errors.append({"field": "created_at_epoch", "error": "missing_or_invalid"})
    else:
        age_seconds = time() - float(created_at_epoch)
        if age_seconds > max_age_seconds:
            errors.append(
                {
                    "field": "created_at_epoch",
                    "error": "stale_package_state",
                    "age_seconds": round(age_seconds, 3),
                    "max_age_seconds": max_age_seconds,
                }
            )
        if age_seconds < -5:
            errors.append(
                {
                    "field": "created_at_epoch",
                    "error": "package_timestamp_in_future",
                    "age_seconds": round(age_seconds, 3),
                }
            )
    if _parse_utc_iso(evidence.get("created_at_utc")) is None:
        errors.append({"field": "created_at_utc", "error": "missing_or_invalid"})

    if not _same_path_text(evidence.get("selected_repo_root"), current.get("selected_repo_root")):
        errors.append(
            {
                "field": "selected_repo_root",
                "error": "wrong_repo_root",
                "expected": current.get("selected_repo_root"),
                "actual": evidence.get("selected_repo_root"),
            }
        )

    evidence_active = evidence.get("active_task_marker") if isinstance(evidence.get("active_task_marker"), dict) else {}
    current_active = current.get("active_task_marker") if isinstance(current.get("active_task_marker"), dict) else {}
    if evidence_active.get("task_ref") != current_active.get("task_ref"):
        errors.append(
            {
                "field": "active_task_marker.task_ref",
                "error": "wrong_task_id",
                "expected": current_active.get("task_ref"),
                "actual": evidence_active.get("task_ref"),
            }
        )

    expected_ref = parse_task_ref(expected_task_ref) if expected_task_ref is not None else parse_task_ref(current_active.get("task_ref"))
    evidence_binding = evidence.get("task_binding") if isinstance(evidence.get("task_binding"), dict) else {}
    if expected_ref is not None and evidence_binding.get("task_ref") != expected_ref.full_id:
        errors.append(
            {
                "field": "task_binding.task_ref",
                "error": "wrong_task_id",
                "expected": expected_ref.full_id,
                "actual": evidence_binding.get("task_ref"),
            }
        )

    evidence_source = evidence.get("task_packet_source") if isinstance(evidence.get("task_packet_source"), dict) else {}
    current_source = current.get("task_packet_source") if isinstance(current.get("task_packet_source"), dict) else {}
    evidence_tasks_json = evidence_source.get("tasks_json") if isinstance(evidence_source.get("tasks_json"), dict) else {}
    current_tasks_json = current_source.get("tasks_json") if isinstance(current_source.get("tasks_json"), dict) else {}
    for key in ("mtime_utc", "size_bytes"):
        if evidence_tasks_json.get(key) != current_tasks_json.get(key):
            errors.append(
                {
                    "field": f"task_packet_source.tasks_json.{key}",
                    "error": "stale_task_source",
                    "expected": current_tasks_json.get(key),
                    "actual": evidence_tasks_json.get(key),
                }
            )
    for object_key in ("parent", "task"):
        evidence_obj = evidence_source.get(object_key) if isinstance(evidence_source.get(object_key), dict) else {}
        current_obj = current_source.get(object_key) if isinstance(current_source.get(object_key), dict) else {}
        for key in ("status", "updatedAt"):
            if evidence_obj.get(key) != current_obj.get(key):
                errors.append(
                    {
                        "field": f"task_packet_source.{object_key}.{key}",
                        "error": "stale_task_packet_claim",
                        "expected": current_obj.get(key),
                        "actual": evidence_obj.get(key),
                    }
                )

    if include_git:
        evidence_git = evidence.get("git") if isinstance(evidence.get("git"), dict) else {}
        current_git = current.get("git") if isinstance(current.get("git"), dict) else {}
        for key in ("dirty_count", "status_counts", "head"):
            if evidence_git.get(key) != current_git.get(key):
                errors.append(
                    {
                        "field": f"git.{key}",
                        "error": "mismatched_git_claim",
                        "expected": current_git.get(key),
                        "actual": evidence_git.get(key),
                    }
                )

    return {
        "schema_version": DIRECT_EVIDENCE_SCHEMA_VERSION,
        "status": "failed" if errors else "ok",
        "checked_at_utc": _utc_iso(time()),
        "errors": errors,
        "direct_evidence_sources": current.get("evidence_sources", []),
    }


def _dirty_summary(
    root: Path,
    scope: dict[str, list[str]],
    mode: str,
    *,
    include_git: bool,
    sample_limit: int = DIRTY_SAMPLE_LIMIT,
) -> dict[str, Any]:
    if not include_git:
        return {"status": "skipped", "reason": "include_git=false"}
    entries = _git_status_entries(root)
    allowed = scope.get("allowed_files") or []
    forbidden = scope.get("forbidden_paths") or []
    buckets: dict[str, list[dict[str, str]]] = {
        "allowed_target_files": [],
        "forbidden_paths": [],
        "unrelated_dirty_paths": [],
    }
    for entry in entries:
        path = entry["path"]
        if any(_matches_prefix(path, item, root) for item in allowed):
            bucket = "allowed_target_files"
        elif any(_matches_prefix(path, item, root) for item in forbidden):
            bucket = "forbidden_paths"
        else:
            bucket = "unrelated_dirty_paths"
        buckets[bucket].append(entry)

    forbidden_prefixes = Counter()
    for entry in buckets["forbidden_paths"]:
        parts = entry["path"].split("/")
        forbidden_prefixes["/".join(parts[:2]) if len(parts) > 1 else parts[0]] += 1

    forbidden_count = len(buckets["forbidden_paths"])
    samples = {name: items[:sample_limit] for name, items in buckets.items()}
    counts = {name: len(items) for name, items in buckets.items()}
    return {
        "total_dirty_paths": len(entries),
        "counts": counts,
        "status_counts": dict(Counter(entry["status"] for entry in entries)),
        "samples": samples,
        "omitted_sample_counts": {name: max(0, counts[name] - len(samples[name])) for name in buckets},
        "forbidden_top_prefixes": dict(forbidden_prefixes.most_common(8)),
        "scope_action": (
            "use_per_task_worktree"
            if forbidden_count and mode in {"implementation", "debugging", "architecture_discovery"}
            else "read_only_safe_mode_for_research" if forbidden_count and mode == "research_only" else "ok"
        ),
        "output_caps": {
            "sample_limit_per_bucket": sample_limit,
            "full_git_status_omitted": True,
        },
    }


def _source_file_inventory(root: Path, rows: dict[str, Any] | None, tasks_json: Path) -> dict[str, Any]:
    included = [str(tasks_json)]
    excluded: list[dict[str, Any]] = []
    if rows:
        included.extend(str(path) for path in rows.get("included_files", []))
        cluster_root = Path(rows["cluster_root"])
        for name in (
            QUEUE_CSV,
            "RESEARCH_CLUSTER_QUEUE.json",
            SIGNAL_CSV,
            "RESEARCH_SIGNAL_INDEX.json",
            DEDUPE_CSV,
            "DEDUPED_SIGNAL_GROUPS.json",
        ):
            path = cluster_root / name
            if path.exists():
                excluded.append(
                    {
                        "path": str(path),
                        "size_bytes": path.stat().st_size,
                        "reason": "large artifact filtered to exact matching rows",
                    }
                )
    return {"included_files": sorted(set(included)), "excluded_large_files": excluded}


def _worktree_advice(ref: TaskRef, dirty: dict[str, Any]) -> dict[str, Any]:
    recommended = dirty.get("scope_action") == "use_per_task_worktree"
    task_slug = ref.full_id.replace(".", "-")
    branch = f"codex/task-{task_slug}"
    worktree = AI_STATION_ROOT / ".worktrees" / f"task-{task_slug}"
    return {
        "recommended": recommended,
        "reason": (
            "Forbidden dirty paths exist in the main workspace; implementation/debugging should isolate in a per-task worktree."
            if recommended
            else "No forbidden dirty paths require worktree isolation for this packet."
        ),
        "branch": branch,
        "worktree_path": str(worktree),
        "example_command": f"git -C {AI_STATION_ROOT} worktree add {worktree} -b {branch}",
    }


def _local_context_policy(mode: str, rows: dict[str, Any] | None) -> dict[str, Any]:
    budgets = {
        "research_only": {"target_tokens": "5k-12k", "max_tokens_before_first_plan": 12000, "max_files_before_first_plan": 4},
        "implementation": {"target_tokens": "8k-20k", "max_tokens_before_first_plan": 20000, "max_files_before_first_plan": 8},
        "debugging": {"target_tokens": "8k-20k", "max_tokens_before_first_plan": 20000, "max_files_before_first_plan": 6},
        "verification": {"target_tokens": "5k-12k", "max_tokens_before_first_plan": 12000, "max_files_before_first_plan": 5},
        "architecture_discovery": {"target_tokens": "20k+ allowed only with cached summary", "max_tokens_before_first_plan": 30000, "max_files_before_first_plan": 18},
    }
    policy = dict(budgets.get(mode, budgets["implementation"]))
    policy.update(
        {
            "if_more_context_needed": "State the specific gap before retrieving more.",
            "semantic_search": "Do not run global semantic_search until mode is known and packet/file budget is exhausted.",
            "memory": "Recall at most top 3 durable memories with one-line summaries after packet creation.",
            "obsidian_qmd": {"allowed": True, "max_results": 5, "max_snippet_chars": 240, "no_note_dumps": True},
            "notebooklm": {
                "allowed": bool(rows) or mode in {"research_only", "architecture_discovery"},
                "safe_use_only": "Use curated sources only; no source uploads or account changes from this packet.",
            },
        }
    )
    return policy


def _do_not_load_rules(mode: str) -> list[str]:
    rules = [
        "Do not dump .taskmaster/tasks/tasks.json or task-master list/show output.",
        "Do not dump parent subtasks; exact subtasks get exact packets only.",
        "Do not print full git status; use dirty-path buckets and capped samples.",
        "Do not print full large CSV/JSON artifacts; filter rows by exact cluster/task id.",
        "Do not read secrets, credentials, browser profiles, model files, Qdrant data, DB files, or live service state.",
    ]
    if mode == "research_only":
        rules.append("Do not mutate service code, installs, models, bookmark DBs, or NotebookLM state.")
    return rules


def _expected_outputs(task: dict[str, Any], rows: dict[str, Any] | None, mode: str) -> list[str]:
    outputs: list[str] = []
    strategy = _compact_text(task.get("testStrategy"), 500)
    if strategy:
        outputs.append(strategy)
    if rows and rows.get("cluster_id"):
        outputs.append(f"Cluster dossier/verifier for {rows['cluster_id']} under {rows.get('cluster_root')}.")
    if mode == "research_only":
        outputs.append("Citation-backed research answer/dossier with implementation gate.")
    return outputs


def _estimate_packet_measurements(packet: dict[str, Any]) -> dict[str, Any]:
    categories = {
        "task_metadata": {
            "task_id": packet.get("task_id"),
            "task": packet.get("task"),
            "parent": packet.get("parent"),
            "scope": packet.get("scope"),
        },
        "source_rows": packet.get("source_rows"),
        "search_snippets": packet.get("local_corpus_permissions"),
        "repo_map": packet.get("repo_map"),
        "tool_output": {"dirty_summary": packet.get("dirty_summary")},
    }
    raw = json.dumps(packet, ensure_ascii=False, separators=(",", ":"))
    return {
        "context_categories": {
            name: {
                "characters": len(json.dumps(value, ensure_ascii=False, separators=(",", ":"))) if value is not None else 0,
                "approx_tokens": _estimate_json_tokens(value) if value is not None else 0,
            }
            for name, value in categories.items()
        },
        "packet_characters": len(raw),
        "packet_approx_tokens": max(1, math.ceil(len(raw) / 4)),
    }


def build_task_packet(
    task_ref: str | None = None,
    *,
    root: Path = AI_STATION_ROOT,
    tasks_json: Path = DEFAULT_TASKS_JSON,
    tag: str = "master",
    include_git: bool = True,
    max_text_chars: int = TEXT_FIELD_LIMIT,
    dirty_sample_limit: int = DIRTY_SAMPLE_LIMIT,
) -> dict[str, Any]:
    """Build a compact exact-task packet suitable for MCP startup retrieval."""

    ref = parse_task_ref(task_ref) if task_ref is not None else default_task_ref()
    if ref is None:
        raise ValueError("A task id or exact subtask id is required, e.g. 156.10")

    tasks = load_tasks(tasks_json=tasks_json, tag=tag)
    parent, subtask = _find_task_ref(tasks, ref)
    selected = subtask or parent
    mode = _infer_mode(parent, selected)
    scope = _atlas_scope(parent)
    rows = _research_rows(root, selected) if mode == "research_only" else None
    inventory = _source_file_inventory(root, rows, tasks_json)
    dirty = _dirty_summary(root, scope, mode, include_git=include_git, sample_limit=dirty_sample_limit)

    task_packet = compact_task(selected, max_text_chars=max_text_chars, include_policy=False) or {}
    if isinstance(selected.get("metadata"), dict):
        metadata = dict(selected["metadata"])
        metadata.pop("subtasks", None)
        if metadata:
            task_packet["metadata"] = metadata

    packet: dict[str, Any] = {
        "schema_version": TASK_PACKET_SCHEMA_VERSION,
        "source": "taskmaster.tasks_json",
        "tasks_json": str(tasks_json),
        "tag": tag,
        "task_id": ref.full_id,
        "parent_id": ref.parent_id,
        "subtask_id": ref.subtask_id,
        "title": selected.get("title"),
        "mode": mode,
        "lane": mode,
        "status": selected.get("status"),
        "parent": {
            "id": parent.get("id"),
            "title": parent.get("title"),
            "status": parent.get("status"),
            "subtask_count": len(parent.get("subtasks") or []) if isinstance(parent.get("subtasks"), list) else 0,
            "note": "Parent description/details/testStrategy/subtasks are intentionally omitted from this packet.",
        },
        "task": task_packet,
        "scope": {
            "allowed_read_paths": sorted(set(scope.get("allowed_files", []) + inventory["included_files"])),
            "allowed_write_paths": scope.get("allowed_files", []),
            "forbidden_paths": scope.get("forbidden_paths", []),
            "scope_source": f"{tasks_json} -> task {ref.parent_id}.metadata.atlas_policy.scope",
        },
        "dirty_summary": dirty,
        "worktree_advice": _worktree_advice(ref, dirty),
        "expected_outputs": _expected_outputs(selected, rows, mode),
        "source_rows": rows,
        "research_requirements": {
            "web_research_required": mode == "research_only",
            "primary_sources_required": True if mode == "research_only" else None,
            "local_rows_required": bool(rows),
            "currentness_required": mode == "research_only",
        },
        "local_corpus_permissions": _local_context_policy(mode, rows),
        "repo_map": {
            "load_before_first_plan": mode == "architecture_discovery",
            "implementation_file_scan_allowed_before_first_plan": mode in {"implementation", "debugging", "architecture_discovery"},
            "note": "Research-only packets do not require repo-wide code discovery.",
        },
        "do_not_load": _do_not_load_rules(mode),
        "included_files": inventory["included_files"],
        "excluded_large_files": inventory["excluded_large_files"],
        "output_caps": {
            "max_task_text_chars": max_text_chars,
            "dirty_sample_limit_per_bucket": dirty_sample_limit,
            "parent_task_bodies_omitted": True,
            "full_git_status_omitted": True,
            "git_summary_mode": "capped_samples" if include_git else "skipped",
        },
        "warnings": [],
    }
    if ref.subtask_id is None:
        packet["warnings"].append("Parent-only task selected; subtasks are not dumped. Use an exact subtask id when available.")
    if dirty.get("scope_action") == "use_per_task_worktree":
        packet["warnings"].append("Forbidden dirty paths exist; use a per-task worktree before implementation/debugging.")
    if dirty.get("scope_action") == "read_only_safe_mode_for_research":
        packet["warnings"].append("Forbidden dirty paths exist; research-only work should remain read-only outside allowed outputs.")
    packet["measurements"] = _estimate_packet_measurements(packet)
    return packet


def _estimate_json_tokens(payload: dict[str, Any]) -> int:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return max(1, math.ceil(len(raw) / 4))


def build_next_task_brief(
    *,
    tasks_json: Path = DEFAULT_TASKS_JSON,
    tag: str = "master",
    task_id: int | None = None,
    max_text_chars: int = 700,
    include_policy: bool = True,
) -> dict[str, Any]:
    """Build a low-token next-task payload from Task Master's JSON state."""

    tasks = load_tasks(tasks_json=tasks_json, tag=tag)
    selected_by = "explicit_task_id" if task_id is not None else "next_ready"
    diagnostics: dict[str, Any]
    if task_id is not None:
        task = next((item for item in tasks if normalize_task_id(item.get("id")) == task_id), None)
        _, diagnostics = select_next_task(tasks)
    else:
        task, diagnostics = select_next_task(tasks)

    task_brief = compact_task(task, max_text_chars=max_text_chars, include_policy=include_policy)
    warnings: list[str] = []
    if not tasks:
        warnings.append("No Task Master tasks were loaded from the requested tag/path.")
    if task_id is not None and task is None:
        warnings.append(f"Explicit task id {task_id} was not found.")
    if diagnostics.get("invalid_dependency_refs"):
        warnings.append(
            "Queue has invalid dependency references; keep using the selected ready task, then repair the queue."
        )

    payload: dict[str, Any] = {
        "schema_version": NEXT_TASK_BRIEF_SCHEMA_VERSION,
        "source": "taskmaster.tasks_json",
        "tasks_json": str(tasks_json),
        "tag": tag,
        "selected_by": selected_by,
        "task": task_brief,
        "queue": diagnostics,
        "warnings": warnings,
        "budget": {
            "target_tokens": 1200,
            "mode": "compact-next-task",
            "omits": ["readiness", "datasets", "plan_alignment", "memory_search", "taskmaster_cli_table"],
        },
    }
    payload["budget"]["estimated_tokens"] = _estimate_json_tokens(payload)
    return payload


def derive_task_prompt(task: dict[str, Any] | None) -> str:
    """Build a routing prompt from the human task record."""

    if not isinstance(task, dict):
        return ""
    parts: list[str] = []
    for label, key in (
        ("Task title", "title"),
        ("Task description", "description"),
        ("Task details", "details"),
        ("Task test strategy", "testStrategy"),
    ):
        value = task.get(key)
        if isinstance(value, str):
            clean = value.strip()
            if clean:
                parts.append(f"{label}: {clean}")
    return "\n".join(parts)
