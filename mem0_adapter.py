from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib import error, request

from context_config import load_context_json
from observability import record_event


MEM0_ROOT = Path("C:/AI_STATION/projects/source/mem0")
if str(MEM0_ROOT) not in sys.path:
    sys.path.insert(0, str(MEM0_ROOT))

try:
    from memory_service_client import (  # type: ignore
        ServiceError,
        get_health,
        get_policy,
        list_memories,
        search_memories,
    )
except Exception as exc:  # pragma: no cover
    ServiceError = RuntimeError
    get_health = None
    get_policy = None
    list_memories = None
    search_memories = None
    mem0_import_error = str(exc)
else:
    mem0_import_error = None


DEFAULT_USER_ID = "amir"
MEM0_MCP_URL = str(
    load_context_json("services.json")
    .get("services", {})
    .get("mem0-memory", {})
    .get("mcp_url", "http://127.0.0.1:8061/mcp")
)
MEM0_MCP_START_SCRIPT = MEM0_ROOT / "scripts" / "start_mcp_server.ps1"
_last_mcp_recovery_attempt = 0.0
_MCP_RECOVERY_COOLDOWN_SECONDS = 30.0


def _mcp_http_available(url: str = MEM0_MCP_URL, *, timeout: int = 2) -> bool:
    req = request.Request(url=url, method="GET")
    try:
        with request.urlopen(req, timeout=timeout):
            return True
    except error.HTTPError as exc:
        return exc.code in {400, 404, 405, 406}
    except Exception:
        return False


def _attempt_mcp_http_recovery() -> tuple[bool, str | None]:
    global _last_mcp_recovery_attempt

    now = time.monotonic()
    if now - _last_mcp_recovery_attempt < _MCP_RECOVERY_COOLDOWN_SECONDS:
        return _mcp_http_available(), "cooldown"

    _last_mcp_recovery_attempt = now
    if not MEM0_MCP_START_SCRIPT.exists():
        return False, f"start script missing: {MEM0_MCP_START_SCRIPT}"

    completed = subprocess.run(
        [
            "powershell.exe",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(MEM0_MCP_START_SCRIPT),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    detail = (completed.stdout or completed.stderr or "").strip() or None
    if completed.returncode != 0:
        return False, detail

    try:
        payload = json.loads(completed.stdout or "{}")
    except json.JSONDecodeError:
        payload = {}

    recovered = _mcp_http_available()
    if recovered:
        return True, str(payload.get("status") or "recovered")
    return False, detail


def _make_document_id(
    memory_id: str, *, user_id: str, agent_id: str | None = None
) -> str:
    safe_agent = agent_id or "-"
    return f"memory::{user_id}::{safe_agent}::{memory_id}"


def _parse_document_id(document_id: str) -> tuple[str, str | None, str]:
    prefix, user_id, agent_id, memory_id = document_id.split("::", 3)
    if prefix != "memory":
        raise RuntimeError(f"Unsupported memory document id: {document_id}")
    return user_id, (None if agent_id == "-" else agent_id), memory_id


def _service_error(message: str) -> RuntimeError:
    if mem0_import_error:
        return RuntimeError(f"{message}: {mem0_import_error}")
    return RuntimeError(message)


def get_manifest() -> dict[str, Any]:
    datasets = load_context_json("datasets.json").get("datasets", [])
    manifest = next(
        item for item in datasets if item.get("dataset_id") == "mem0-memory"
    )
    payload = dict(manifest)
    payload["status"] = get_live_status()
    return payload


def get_live_status() -> dict[str, Any]:
    if get_health is None or get_policy is None:
        return {
            "status": "degraded",
            "error": _service_error("Mem0 client imports unavailable").args[0],
        }
    try:
        health = get_health(ensure_service=False, timeout=2)
        mcp_http_ok = _mcp_http_available()
        recovery_note: str | None = None
        if not mcp_http_ok:
            mcp_http_ok, recovery_note = _attempt_mcp_http_recovery()
        payload = {
            "status": "ok",
            "health": health,
            "transport": "http",
            "mcp_url": MEM0_MCP_URL,
            "mcp_http_status": "ok" if mcp_http_ok else "degraded",
        }
        try:
            payload["policy"] = get_policy(ensure_service=False, timeout=2)
        except ServiceError as exc:
            payload["status"] = "degraded"
            payload["error"] = str(exc)
        if not mcp_http_ok:
            payload["status"] = "degraded"
            payload["mcp_error"] = "Mem0 MCP HTTP endpoint is unavailable."
            if recovery_note:
                payload["mcp_recovery_note"] = recovery_note
        elif recovery_note:
            payload["mcp_recovery_note"] = recovery_note
        return payload
    except ServiceError as exc:
        return {
            "status": "degraded",
            "error": str(exc),
            "hint": "Mem0 stays on its own write surface; gateway proxies read-only recall.",
        }


def _normalize_memory_result(
    item: dict[str, Any], *, user_id: str, agent_id: str | None
) -> dict[str, Any]:
    metadata = dict(item.get("metadata") or {})
    memory_id = str(item.get("id") or "")
    memory_text = str(item.get("memory") or "")
    confidence = float(metadata.get("confidence", item.get("score", 0.0) or 0.0))
    source_doc = str(metadata.get("source_doc") or f"mem0://{memory_id}")
    return {
        "document_id": _make_document_id(memory_id, user_id=user_id, agent_id=agent_id),
        "dataset_id": "mem0-memory",
        "score": float(item.get("score", 0.0) or 0.0),
        "snippet": memory_text[:320],
        "source_path_or_url": source_doc,
        "metadata": {
            "memory_id": memory_id,
            "category": metadata.get("category"),
            "project": metadata.get("project"),
            "confidence": metadata.get("confidence"),
            "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
            "user_id": item.get("user_id", user_id),
            "role": item.get("role"),
            "source_doc": metadata.get("source_doc"),
            "authority": "mem0-memory",
            "authority_tier": 1,
            "raw_score": item.get("score", 0.0),
        },
        "confidence": max(0.0, min(1.0, confidence)),
    }


def search(
    query: str,
    *,
    limit: int = 5,
    filters: dict[str, Any] | None = None,
    trace_id: str | None = None,
) -> list[dict[str, Any]]:
    started = time.perf_counter()
    if search_memories is None:
        raise _service_error("Mem0 search client unavailable")

    filters = filters or {}
    user_id = str(filters.get("user_id") or DEFAULT_USER_ID)
    raw_agent_id = filters.get("agent_id")
    agent_id = None if raw_agent_id in {None, "", "-"} else str(raw_agent_id)
    try:
        response = search_memories(
            {
                "query": query,
                "user_id": user_id,
                "agent_id": agent_id,
                "limit": limit,
            }
        )
    except ServiceError as exc:
        record_event(
            "adapter_search_error",
            trace_id=trace_id,
            adapter="mem0-memory",
            query_preview=query[:160],
            limit=limit,
            user_id=user_id,
            agent_id=agent_id,
            error=str(exc),
        )
        raise RuntimeError(str(exc)) from exc

    payload = [
        _normalize_memory_result(dict(item), user_id=user_id, agent_id=agent_id)
        for item in response.get("results", [])
        if isinstance(item, dict)
    ]
    record_event(
        "adapter_search",
        trace_id=trace_id,
        adapter="mem0-memory",
        query_preview=query[:160],
        limit=limit,
        user_id=user_id,
        agent_id=agent_id,
        result_count=len(payload),
        latency_ms=round((time.perf_counter() - started) * 1000, 2),
    )
    return payload


def get_document(document_id: str) -> dict[str, Any]:
    if list_memories is None:
        raise _service_error("Mem0 list client unavailable")
    user_id, agent_id, memory_id = _parse_document_id(document_id)
    try:
        response = list_memories(
            {
                "user_id": user_id,
                "agent_id": agent_id,
                "limit": 200,
            }
        )
    except ServiceError as exc:
        raise RuntimeError(str(exc)) from exc

    for item in response.get("results", []):
        if not isinstance(item, dict) or str(item.get("id")) != memory_id:
            continue
        metadata = dict(item.get("metadata") or {})
        memory_text = str(item.get("memory") or "")
        return {
            "document_id": document_id,
            "full_content": memory_text,
            "source_url": str(metadata.get("source_doc") or f"mem0://{memory_id}"),
            "metadata": {
                "memory_id": memory_id,
                "user_id": item.get("user_id", user_id),
                "agent_id": agent_id,
                "project": metadata.get("project"),
                "category": metadata.get("category"),
                "created_at": item.get("created_at"),
                "updated_at": item.get("updated_at"),
                "authority": "mem0-memory",
            },
        }

    raise RuntimeError(f"No memory document found for {document_id}")
