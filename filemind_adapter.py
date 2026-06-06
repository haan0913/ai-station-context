from __future__ import annotations

import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any

from context_config import load_context_json
from observability import record_event
from runtime import apply_offline_env


AI_STATION_ROOT = Path("C:/AI_STATION")
if str(AI_STATION_ROOT) not in sys.path:
    sys.path.insert(0, str(AI_STATION_ROOT))


_WARMUP_LOCK = threading.Lock()
_WARMUP_STATE: dict[str, Any] = {
    "status": "idle",
    "started_at": None,
    "completed_at": None,
    "elapsed_ms": None,
    "error": None,
}
_WARMUP_THREAD: threading.Thread | None = None
TRUE_ENV_VALUES = {"1", "true", "yes"}

CONTEXT_QUERY_TERMS = (
    "ai_station",
    "architecture",
    "authority",
    "canonical",
    "context",
    "filemind",
    "handoff",
    "manifest",
    "mcp",
    "mem0",
    "memory",
    "plan",
    "policy",
    "qdrant",
    "routing",
    "shared",
)
LOW_VALUE_PATH_FRAGMENTS = (
    "/review/duplicates/",
    "/vendor_imports/",
    "/.tmp/",
    "/plugins/marketplaces/",
    "/subagents/",
    "/__pycache__/",
)
CANONICAL_PATH_BONUSES = (
    ("hub/AGENTS.md", 0.2),
    ("hub/docs/context/", 0.9),
    ("hub/docs/MEM0_STANDALONE_MEMORY_PLAN.md", 0.82),
    ("hub/docs/MEM0_OPERATING_POLICY.md", 0.78),
    ("hub/docs/HANDOFF.md", 0.64),
    ("hub/docs/", 0.38),
    ("projects/source/ai_station_context/", 0.38),
    ("projects/source/mem0/", 0.28),
    ("filemind/README.md", 0.2),
    ("filemind/PROJECT_PLAN.md", 0.2),
    ("filemind/SYSTEM_NOTES.md", 0.2),
    ("filemind/docs/", 0.16),
)
CONTEXT_LOW_VALUE_PATH_FRAGMENTS = (
    "/hub/research/",
    "/proof/",
    "/niah/",
)
QUERY_STOPWORDS = {
    "and",
    "doc",
    "docs",
    "explain",
    "file",
    "find",
    "for",
    "from",
    "http",
    "https",
    "into",
    "layer",
    "path",
    "that",
    "the",
    "this",
    "truth",
    "with",
    "where",
}
FILE_LOOKUP_EXTENSIONS = {
    ".bat",
    ".cfg",
    ".csv",
    ".css",
    ".html",
    ".ini",
    ".js",
    ".json",
    ".jsonl",
    ".jsx",
    ".md",
    ".ps1",
    ".py",
    ".sh",
    ".sql",
    ".toml",
    ".ts",
    ".tsx",
    ".txt",
    ".xml",
    ".yaml",
    ".yml",
}
FILE_LOOKUP_RE = re.compile(
    r"(?i)(?:[A-Za-z]:[\\/])?(?:[\w.@+#%~-]+[\\/])*[\w.@+#%~-]+\.[a-z0-9]{1,10}"
)
AUTHORITY_DOC_CANDIDATES = (
    "hub/docs/context/CURRENT_CONTEXT_STATUS.md",
    "hub/docs/HANDOFF.md",
    "hub/docs/MEM0_OPERATING_POLICY.md",
    "hub/docs/MEM0_STANDALONE_MEMORY_PLAN.md",
    "hub/docs/FILEMIND_QUICK_REF.md",
)
SNIPPET_ENRICH_PREFIXES = (
    "hub/docs/",
    "projects/source/ai_station_context/",
    "projects/source/mem0/",
    "filemind/",
)


def _normalize_file_path(file_path: str) -> str:
    normalized = file_path.replace("\\", "/").lstrip("/")
    if Path(file_path).is_absolute():
        try:
            normalized = str(Path(file_path).resolve().relative_to(AI_STATION_ROOT)).replace("\\", "/")
        except Exception:
            normalized = str(Path(file_path).resolve()).replace("\\", "/")
    return normalized


def _is_context_query(query: str) -> bool:
    lowered = query.lower()
    return any(term in lowered for term in CONTEXT_QUERY_TERMS)


def _query_terms(query: str) -> list[str]:
    cleaned = re.sub(r"[^a-z0-9_./:-]+", " ", query.lower())
    terms: list[str] = []
    seen: set[str] = set()
    for raw_term in cleaned.split():
        term = raw_term.strip("._:/-")
        if not term or term.isdigit() or term in QUERY_STOPWORDS:
            continue
        if len(term) < 3 and term not in {"ai", "md", "mcp", "py"}:
            continue
        if term not in seen:
            seen.add(term)
            terms.append(term)
    return terms[:12]


def _file_lookup_terms(query: str) -> list[str]:
    terms: list[str] = []
    seen: set[str] = set()
    for match in FILE_LOOKUP_RE.finditer(query):
        token = match.group(0).replace("\\", "/").strip().strip("\"'`;,()[]{}<>").lstrip("./").lower()
        if not token:
            continue
        suffix = Path(token).suffix.lower()
        if suffix not in FILE_LOOKUP_EXTENSIONS:
            continue
        if token not in seen:
            seen.add(token)
            terms.append(token)
    return terms


def _read_source_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""


def _split_text_blocks(text: str) -> list[str]:
    normalized = text.replace("\r\n", "\n").strip()
    if not normalized:
        return []

    parts = re.split(r"(?m)^(#{1,6}\s+.+)$", normalized)
    blocks: list[str] = []
    if len(parts) > 1:
        preamble = parts[0].strip()
        if preamble:
            blocks.extend(block.strip() for block in re.split(r"\n{2,}", preamble) if block.strip())
        for index in range(1, len(parts), 2):
            header = parts[index].strip()
            body = parts[index + 1] if index + 1 < len(parts) else ""
            section = f"{header}\n{body}".strip()
            if len(section) <= 1200:
                blocks.append(section)
                continue
            paragraphs = [para.strip() for para in re.split(r"\n{2,}", body) if para.strip()]
            current = header
            for para in paragraphs:
                candidate = f"{current}\n\n{para}".strip()
                if len(candidate) > 1200 and current.strip() != header.strip():
                    blocks.append(current.strip())
                    current = f"{header}\n\n{para}".strip()
                else:
                    current = candidate
            if current.strip():
                blocks.append(current.strip())
    else:
        blocks = [block.strip() for block in re.split(r"\n{2,}", normalized) if block.strip()]

    return blocks or [normalized]


def _text_relevance_score(text: str, query: str, terms: list[str] | None = None) -> float:
    lowered = text.lower()
    query_lower = query.lower().strip()
    query_terms = terms or _query_terms(query)
    score = 0.0
    if query_lower and query_lower in lowered:
        score += 3.0
    for term in query_terms:
        if term in lowered:
            score += 1.0 + min(0.3, lowered.count(term) * 0.05)
    if text.lstrip().startswith("#"):
        score += 0.15
    return score


def _trim_snippet(text: str, query: str, *, max_chars: int = 340) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    if len(compact) <= max_chars:
        return compact

    lowered = compact.lower()
    positions = [lowered.find(term) for term in _query_terms(query) if lowered.find(term) >= 0]
    if positions:
        start = max(0, min(positions) - 80)
        end = min(len(compact), start + max_chars)
        snippet = compact[start:end].strip()
        if start > 0:
            snippet = f"...{snippet}"
        if end < len(compact):
            snippet = f"{snippet}..."
        return snippet

    return f"{compact[: max_chars - 3].rstrip()}..."


def _select_relevant_snippet(text: str, query: str) -> str:
    blocks = _split_text_blocks(text)
    if not blocks:
        return ""

    query_terms = _query_terms(query)
    ranked_blocks = sorted(
        blocks,
        key=lambda block: (_text_relevance_score(block, query, query_terms), -blocks.index(block)),
        reverse=True,
    )
    best = ranked_blocks[0]
    return _trim_snippet(best, query)


def _score_path_bias(file_path: str, *, category: str | None, file_type: str | None, query: str) -> float:
    normalized = _normalize_file_path(file_path)
    bias = 0.0
    is_context_query = _is_context_query(query)

    for fragment in LOW_VALUE_PATH_FRAGMENTS:
        if fragment in f"/{normalized}":
            bias -= 0.45
    if normalized.endswith(".meta.json"):
        bias -= 0.3

    for prefix, value in CANONICAL_PATH_BONUSES:
        if normalized == prefix or normalized.startswith(prefix):
            bias += value
            break

    if is_context_query:
        for fragment in CONTEXT_LOW_VALUE_PATH_FRAGMENTS:
            if fragment in f"/{normalized}":
                bias -= 0.5
        if (category or "") == "research":
            bias -= 0.3
        if normalized.startswith("projects/") and not normalized.startswith("projects/source/"):
            bias -= 0.18
        if normalized.startswith("hub/docs/"):
            bias += 0.16
        if (category or "") == "documentation":
            bias += 0.18
        if file_type == ".md":
            bias += 0.12
        elif file_type == ".json":
            bias += 0.02
        elif file_type in {".py", ".toml"}:
            bias += 0.04

    return bias


def _base_score(raw_score: float, *, query: str, snippet: str, category: str | None, file_type: str | None) -> float:
    if not _is_context_query(query):
        return raw_score

    score = min(raw_score, 1.0)
    if not snippet.strip():
        score -= 0.55
    if not category:
        score -= 0.12
    if not file_type:
        score -= 0.08
    return score


def _search_specs(query: str, *, filters: dict[str, Any], candidate_limit: int) -> list[dict[str, Any]]:
    specs = [
        {
            "query": query,
            "top_k": candidate_limit,
            "file_type": filters.get("file_type"),
            "category": filters.get("category"),
            "use_hybrid": True,
            "use_hyde": False,
        }
    ]
    if _is_context_query(query) and not filters.get("category"):
        specs.append(
            {
                "query": query,
                "top_k": candidate_limit,
                "file_type": filters.get("file_type"),
                "category": "documentation",
                "use_hybrid": True,
                "use_hyde": False,
            }
        )
    return specs


def _should_enrich_snippet(file_path: str, snippet: str, query: str) -> bool:
    if not _is_context_query(query):
        return False
    normalized = _normalize_file_path(file_path)
    if len(snippet.strip()) < 80:
        return True
    return normalized.startswith(SNIPPET_ENRICH_PREFIXES)


def _enrich_payload_snippets(items: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    query_terms = _query_terms(query)
    for item in items:
        source_path = str(item.get("source_path_or_url") or "")
        snippet = str(item.get("snippet") or "")
        if not source_path or not _should_enrich_snippet(source_path, snippet, query):
            enriched.append(item)
            continue

        source = Path(source_path)
        if not source.exists():
            enriched.append(item)
            continue

        text = _read_source_text(source)
        if not text:
            enriched.append(item)
            continue

        enriched_snippet = _select_relevant_snippet(text, query)
        if not enriched_snippet:
            enriched.append(item)
            continue

        metadata = dict(item.get("metadata") or {})
        overlap_bonus = min(0.35, _text_relevance_score(enriched_snippet, query, query_terms) * 0.04)
        updated = dict(item)
        updated["snippet"] = enriched_snippet
        updated["score"] = float(item.get("score", 0.0)) + overlap_bonus
        metadata["snippet_source"] = "filesystem"
        updated["metadata"] = metadata
        enriched.append(updated)
    return enriched


def _authority_doc_payload(query: str, *, filters: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    filters = filters or {}
    if not _is_context_query(query):
        return []
    if _file_lookup_terms(query):
        return []
    if filters.get("category") not in {None, "documentation"}:
        return []

    query_terms = _query_terms(query)
    payload: list[dict[str, Any]] = []
    for rel_path in AUTHORITY_DOC_CANDIDATES:
        path = (AI_STATION_ROOT / rel_path).resolve()
        if not path.exists():
            continue
        file_type = path.suffix.lower()
        if filters.get("file_type") and filters.get("file_type") != file_type:
            continue
        text = _read_source_text(path)
        if not text:
            continue

        text_score = _text_relevance_score(text[:16000], query, query_terms)
        if text_score <= 0:
            continue

        snippet = _select_relevant_snippet(text, query)
        score = 0.18 + _score_path_bias(rel_path, category="documentation", file_type=file_type, query=query)
        score += min(0.45, text_score * 0.05)
        payload.append(
            {
                "document_id": _make_document_id(rel_path, 0),
                "dataset_id": "filemind-main",
                "score": score,
                "snippet": snippet,
                "source_path_or_url": str(path),
                "metadata": {
                    "chunk_index": 0,
                    "category": "documentation",
                    "file_type": file_type,
                    "mtime": path.stat().st_mtime,
                    "raw_score": 0.0,
                    "synthetic_authority_doc": True,
                },
                "confidence": max(0.0, min(1.0, score)),
            }
        )
    return payload


def _merge_authority_payload(
    items: list[dict[str, Any]], authority_items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    if not authority_items:
        return items

    merged = list(items)
    first_index_by_source: dict[str, int] = {}
    for index, item in enumerate(merged):
        source = str(item.get("source_path_or_url") or "")
        if source and source not in first_index_by_source:
            first_index_by_source[source] = index

    for authority_item in authority_items:
        source = str(authority_item.get("source_path_or_url") or "")
        existing_index = first_index_by_source.get(source)
        if existing_index is None:
            first_index_by_source[source] = len(merged)
            merged.append(authority_item)
            continue

        current = dict(merged[existing_index])
        current_metadata = dict(current.get("metadata") or {})
        authority_metadata = dict(authority_item.get("metadata") or {})
        if len(str(current.get("snippet") or "").strip()) < len(str(authority_item.get("snippet") or "").strip()):
            current["snippet"] = authority_item.get("snippet", "")
        current["score"] = max(float(current.get("score", 0.0)), float(authority_item.get("score", 0.0)))
        current_metadata.update(authority_metadata)
        current["metadata"] = current_metadata
        current["confidence"] = max(float(current.get("confidence", 0.0)), float(authority_item.get("confidence", 0.0)))
        merged[existing_index] = current

    return merged


def _dedupe_payload(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: dict[tuple[str, str], dict[str, Any]] = {}
    passthrough: list[dict[str, Any]] = []

    for item in items:
        source_path = str(item.get("source_path_or_url") or "")
        basename = Path(source_path).name.lower()
        snippet = " ".join(str(item.get("snippet") or "").split())[:240]
        if not basename or not snippet:
            passthrough.append(item)
            continue
        key = (basename, snippet)
        existing = deduped.get(key)
        if existing is None or float(item.get("score", 0.0)) > float(existing.get("score", 0.0)):
            deduped[key] = item

    return [*deduped.values(), *passthrough]


def _make_document_id(file_path: str, chunk_index: int) -> str:
    return f"filemind::{chunk_index}::{file_path}"


def _parse_document_id(document_id: str) -> tuple[int, Path]:
    prefix, chunk_index, file_path = document_id.split("::", 2)
    if prefix != "filemind":
        raise RuntimeError(f"Unsupported FileMind document id: {document_id}")
    path = Path(file_path)
    if not path.is_absolute():
        path = (AI_STATION_ROOT / path).resolve()
    return int(chunk_index), path


def get_manifest() -> dict[str, Any]:
    datasets = load_context_json("datasets.json").get("datasets", [])
    manifest = next(item for item in datasets if item.get("dataset_id") == "filemind-main")
    payload = dict(manifest)
    payload["status"] = get_live_status()
    return payload


def get_live_status() -> dict[str, Any]:
    apply_offline_env()
    try:
        from filemind.catalog import Catalog
        from filemind.config import config as filemind_config
        from filemind.vector_store import VectorStore
    except Exception as exc:
        return {"status": "degraded", "error": f"imports failed: {exc}"}

    warmup_state = get_warmup_state()
    if _status_auto_warm_enabled() and _warmup_retry_due(warmup_state):
        warm_runtime(block=False)
        warmup_state = get_warmup_state()

    status: dict[str, Any] = {
        "status": "ok",
        "index_dir": str(filemind_config.index_dir),
        "sqlite_db": str(filemind_config.sqlite_db),
        "qdrant_mode": filemind_config.qdrant_mode,
        "qdrant_url": filemind_config.qdrant_url,
        "qdrant_path": str(filemind_config.qdrant_path),
        "warmup": warmup_state,
    }

    catalog = None
    vector_store = None
    try:
        catalog = Catalog()
        catalog.init_db()
        status["file_count"] = int(catalog.get_stats().get("total_files", 0) or 0)
    except Exception as exc:
        status["status"] = "degraded"
        status["error"] = f"catalog unavailable: {exc}"
    finally:
        if catalog is not None:
            catalog.close()

    try:
        vector_store = VectorStore()
        status["chunk_count"] = int(vector_store.count())
    except Exception as exc:
        status["status"] = "degraded"
        status["error"] = f"vector store unavailable: {exc}"
    finally:
        if vector_store is not None:
            vector_store.close()

    return status


def get_warmup_state() -> dict[str, Any]:
    with _WARMUP_LOCK:
        return dict(_WARMUP_STATE)


def _warmup_retry_due(state: dict[str, Any], *, min_retry_seconds: float = 60.0) -> bool:
    status = str(state.get("status") or "").strip().lower()
    if status == "idle":
        return True
    if status != "degraded":
        return False

    completed_at = state.get("completed_at")
    try:
        completed_at_value = float(completed_at)
    except (TypeError, ValueError):
        return True
    return (time.time() - completed_at_value) >= min_retry_seconds


def _status_auto_warm_enabled() -> bool:
    """Return whether status/readiness probes may trigger FileMind warmup.

    Loading the local embedding model from a health/readiness probe can starve
    the Windows MCP HTTP process. Searches still warm FileMind on demand; status
    probes only report the current warmup state unless this is explicitly opted
    in for diagnostics.
    """

    return os.environ.get("AI_STATION_FILEMIND_STATUS_AUTO_WARM", "").strip().lower() in TRUE_ENV_VALUES


def _mark_warmup_ready(*, started_perf: float | None = None) -> dict[str, Any]:
    now = time.time()
    elapsed_ms = round((time.perf_counter() - started_perf) * 1000, 2) if started_perf is not None else None
    with _WARMUP_LOCK:
        started_at = _WARMUP_STATE.get("started_at")
        if started_at is None:
            started_at = round(now - ((elapsed_ms or 0.0) / 1000.0), 3)
        if elapsed_ms is None:
            existing_elapsed = _WARMUP_STATE.get("elapsed_ms")
            if existing_elapsed is not None:
                elapsed_ms = existing_elapsed
            else:
                elapsed_ms = round(max(now - float(started_at), 0.0) * 1000, 2)
        _WARMUP_STATE.update(
            {
                "status": "ready",
                "started_at": started_at,
                "completed_at": round(now, 3),
                "elapsed_ms": elapsed_ms,
                "error": None,
            }
        )
        return dict(_WARMUP_STATE)


def _warm_runtime_blocking() -> dict[str, Any]:
    started = time.perf_counter()
    with _WARMUP_LOCK:
        _WARMUP_STATE.update(
            {
                "status": "warming",
                "started_at": round(time.time(), 3),
                "completed_at": None,
                "elapsed_ms": None,
                "error": None,
            }
        )
    try:
        from filemind.embedder import get_embedder

        embedder = get_embedder()
        _ = embedder.model
        with _WARMUP_LOCK:
            _WARMUP_STATE.update(
                {
                    "status": "ready",
                    "completed_at": round(time.time(), 3),
                    "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
                    "error": None,
                }
            )
            return dict(_WARMUP_STATE)
    except Exception as exc:
        with _WARMUP_LOCK:
            _WARMUP_STATE.update(
                {
                    "status": "degraded",
                    "completed_at": round(time.time(), 3),
                    "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
                    "error": str(exc),
                }
            )
            return dict(_WARMUP_STATE)


def warm_runtime(*, block: bool = False) -> dict[str, Any]:
    global _WARMUP_THREAD
    state = get_warmup_state()
    if state.get("status") == "ready":
        return state
    if block:
        if _WARMUP_THREAD is not None and _WARMUP_THREAD.is_alive():
            _WARMUP_THREAD.join()
            return get_warmup_state()
        return _warm_runtime_blocking()
    with _WARMUP_LOCK:
        if _WARMUP_THREAD is not None and _WARMUP_THREAD.is_alive():
            return dict(_WARMUP_STATE)
        _WARMUP_THREAD = threading.Thread(target=_warm_runtime_blocking, name="filemind-warmup", daemon=True)
        _WARMUP_THREAD.start()
        return dict(_WARMUP_STATE)


def _resolve_reranking_enabled(filters: dict[str, Any]) -> bool:
    for key in ("reranking", "rerank"):
        if key in filters:
            return _coerce_bool(filters[key])
    from filemind.config import config as filemind_config

    return bool(filemind_config.enable_reranking)


def _coerce_bool(value: Any) -> bool:
    """Interpret common JSON/query-string boolean spellings."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "t", "yes", "y", "on"}:
            return True
        if normalized in {"0", "false", "f", "no", "n", "off", ""}:
            return False
    return bool(value)


def search(
    query: str,
    *,
    limit: int = 5,
    filters: dict[str, Any] | None = None,
    trace_id: str | None = None,
) -> list[dict[str, Any]]:
    started = time.perf_counter()
    apply_offline_env()
    try:
        from filemind.search import SearchEngine
    except Exception as exc:
        record_event(
            "adapter_search_error",
            trace_id=trace_id,
            adapter="filemind-main",
            query_preview=query[:160],
            limit=limit,
            error=str(exc),
        )
        raise RuntimeError(f"FileMind search import failed: {exc}") from exc

    filters = filters or {}
    reranking_enabled = _resolve_reranking_enabled(filters)
    candidate_limit = max(max(1, limit) * 8, 24)
    if _is_context_query(query):
        candidate_limit = max(candidate_limit, 72)
    search_started = time.perf_counter()
    with SearchEngine(reranking=reranking_enabled) as engine:
        merged_results: dict[tuple[str, int], Any] = {}
        for spec in _search_specs(query, filters=filters, candidate_limit=candidate_limit):
            for item in engine.search(**spec)[:candidate_limit]:
                key = (str(item.file_path), int(item.chunk_index))
                existing = merged_results.get(key)
                if existing is None or float(item.score) > float(existing.score):
                    merged_results[key] = item
        results = list(merged_results.values())
    _mark_warmup_ready(started_perf=search_started)

    payload: list[dict[str, Any]] = []
    for item in results[:candidate_limit]:
        raw_score = float(item.score)
        adjusted_score = _base_score(
            raw_score,
            query=query,
            snippet=item.snippet,
            category=item.category,
            file_type=item.file_type,
        ) + _score_path_bias(
            item.file_path,
            category=item.category,
            file_type=item.file_type,
            query=query,
        )
        confidence = max(0.0, min(1.0, adjusted_score))
        payload.append(
            {
                "document_id": _make_document_id(item.file_path, item.chunk_index),
                "dataset_id": "filemind-main",
                "score": adjusted_score,
                "snippet": item.snippet,
                "source_path_or_url": str((AI_STATION_ROOT / item.file_path).resolve())
                if not Path(item.file_path).is_absolute()
                else item.file_path,
                "metadata": {
                    "chunk_index": item.chunk_index,
                    "category": item.category,
                    "file_type": item.file_type,
                    "mtime": item.mtime,
                    "raw_score": raw_score,
                },
                "confidence": confidence,
            }
        )
    payload = _enrich_payload_snippets(payload, query)
    payload = _merge_authority_payload(payload, _authority_doc_payload(query, filters=filters))
    payload = _dedupe_payload(payload)
    payload.sort(key=lambda item: float(item.get("score", 0.0)), reverse=True)
    final_payload = payload[:limit]
    record_event(
        "adapter_search",
        trace_id=trace_id,
        adapter="filemind-main",
        query_preview=query[:160],
        limit=limit,
        result_count=len(final_payload),
        filter_keys=sorted(str(key) for key in filters.keys()),
        reranking_enabled=reranking_enabled,
        latency_ms=round((time.perf_counter() - started) * 1000, 2),
    )
    return final_payload


def get_document(document_id: str) -> dict[str, Any]:
    chunk_index, file_path = _parse_document_id(document_id)
    if not file_path.exists():
        raise RuntimeError(f"FileMind document path no longer exists: {file_path}")
    content = file_path.read_text(encoding="utf-8", errors="replace")
    return {
        "document_id": document_id,
        "full_content": content,
        "source_url": str(file_path),
        "metadata": {
            "chunk_index": chunk_index,
            "path": str(file_path),
            "size_bytes": file_path.stat().st_size,
        },
    }
