from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Any

from qdrant_client import QdrantClient

from context_config import load_context_json, resolve_bookmark_db_path, resolve_bookmark_qdrant_path
from observability import record_event


XMCP_ROOT = Path("C:/AI_STATION/projects/repos/xmcp")
if str(XMCP_ROOT) not in sys.path:
    sys.path.insert(0, str(XMCP_ROOT))

from bookmark_research import connect_db  # noqa: E402
from bookmark_semantic import DEFAULT_COLLECTION_NAME, OllamaClient, ensure_semantic_schema  # noqa: E402


def _make_document_id(tweet_id: str) -> str:
    return f"bookmark::{tweet_id}"


def _parse_document_id(document_id: str) -> str:
    prefix, tweet_id = document_id.split("::", 1)
    if prefix != "bookmark":
        raise RuntimeError(f"Unsupported bookmark document id: {document_id}")
    return tweet_id


def _get_client() -> QdrantClient:
    env_url = os.environ.get("AI_STATION_BOOKMARK_QDRANT_URL")
    if env_url:
        return QdrantClient(url=env_url)

    shared_url = load_context_json("services.json").get("services", {}).get("qdrant-shared", {}).get("url")
    if shared_url and os.environ.get("AI_STATION_USE_SHARED_QDRANT") == "1":
        return QdrantClient(url=shared_url)

    qdrant_path = resolve_bookmark_qdrant_path()
    qdrant_path.mkdir(parents=True, exist_ok=True)
    return QdrantClient(path=str(qdrant_path))


def _describe_qdrant_target() -> str:
    env_url = os.environ.get("AI_STATION_BOOKMARK_QDRANT_URL")
    if env_url:
        return env_url

    shared_url = load_context_json("services.json").get("services", {}).get("qdrant-shared", {}).get("url")
    if shared_url and os.environ.get("AI_STATION_USE_SHARED_QDRANT") == "1":
        return str(shared_url)

    return str(resolve_bookmark_qdrant_path())


def get_manifest() -> dict[str, Any]:
    datasets = load_context_json("datasets.json").get("datasets", [])
    manifest = next(item for item in datasets if item.get("dataset_id") == "bookmark-library")
    payload = dict(manifest)
    payload["status"] = get_live_status()
    return payload


def get_live_status() -> dict[str, Any]:
    db_path = resolve_bookmark_db_path()
    con = connect_db(db_path)
    ensure_semantic_schema(con)
    status: dict[str, Any] = {
        "status": "ok",
        "db_path": str(db_path),
        "qdrant_target": _describe_qdrant_target(),
        "qdrant_path": str(resolve_bookmark_qdrant_path()),
        "collection_name": DEFAULT_COLLECTION_NAME,
    }
    try:
        status["library_items"] = int(con.execute("SELECT COUNT(*) FROM library_items").fetchone()[0])
        status["semantic_chunks"] = int(con.execute("SELECT COUNT(*) FROM semantic_chunks").fetchone()[0])
        status["indexed_chunks"] = int(
            con.execute("SELECT COUNT(*) FROM semantic_chunks WHERE embedding_status = 'indexed'").fetchone()[0]
        )

        client = None
        try:
            client = _get_client()
            collection_exists = bool(client.collection_exists(DEFAULT_COLLECTION_NAME))
            status["collection_exists"] = collection_exists
            if not collection_exists:
                status["status"] = "degraded"
                status["error"] = f"Qdrant collection `{DEFAULT_COLLECTION_NAME}` is missing."
        except Exception as exc:
            status["status"] = "degraded"
            status["error"] = f"semantic store unavailable: {exc}"
        finally:
            if client is not None:
                close = getattr(client, "close", None)
                if callable(close):
                    close()
        return status
    except Exception as exc:
        status["status"] = "degraded"
        status["error"] = f"bookmark catalog unavailable: {exc}"
        return status
    finally:
        con.close()


def search(
    query: str,
    *,
    limit: int = 5,
    filters: dict[str, Any] | None = None,
    trace_id: str | None = None,
) -> list[dict[str, Any]]:
    started = time.perf_counter()
    filters = filters or {}
    client = _get_client()
    ollama = OllamaClient()
    vector = ollama.embed(query, model="nomic-embed-text:latest")
    response = client.query_points(
        collection_name=DEFAULT_COLLECTION_NAME,
        query=vector,
        limit=max(limit * 4, limit),
    )

    payload: list[dict[str, Any]] = []
    include_direct_replies = bool(filters.get("include_direct_replies", False))
    priority_min = filters.get("priority_min")
    for hit in response.points:
        point_payload = hit.payload or {}
        metadata = point_payload.get("metadata") or {}
        if not include_direct_replies and metadata.get("role") == "direct_reply":
            continue
        if priority_min is not None and int(point_payload.get("priority_score") or 0) < int(priority_min):
            continue
        payload.append(
            {
                "document_id": _make_document_id(str(point_payload.get("bookmark_tweet_id"))),
                "dataset_id": "bookmark-library",
                "score": float(hit.score),
                "snippet": str(point_payload.get("text") or "")[:320],
                "source_path_or_url": f"https://x.com/i/web/status/{point_payload.get('bookmark_tweet_id')}",
                "metadata": {
                    "bookmark_tweet_id": point_payload.get("bookmark_tweet_id"),
                    "source_kind": point_payload.get("source_kind"),
                    "title": point_payload.get("title"),
                    "summary": point_payload.get("summary"),
                    "primary_topics": point_payload.get("primary_topics") or [],
                },
                "confidence": max(0.0, min(1.0, float(hit.score))),
            }
        )
        if len(payload) >= limit:
            break
    client.close()
    record_event(
        "adapter_search",
        trace_id=trace_id,
        adapter="bookmark-library",
        query_preview=query[:160],
        limit=limit,
        result_count=len(payload),
        filter_keys=sorted(str(key) for key in filters.keys()),
        latency_ms=round((time.perf_counter() - started) * 1000, 2),
    )
    return payload


def get_document(document_id: str) -> dict[str, Any]:
    tweet_id = _parse_document_id(document_id)
    db_path = resolve_bookmark_db_path()
    con = connect_db(db_path)
    ensure_semantic_schema(con)
    try:
        rows = con.execute(
            """
            SELECT li.title, li.summary, sc.text, sc.source_kind, sc.chunk_index
            FROM semantic_chunks sc
            LEFT JOIN library_items li ON li.bookmark_tweet_id = sc.bookmark_tweet_id
            WHERE sc.bookmark_tweet_id = ?
            ORDER BY sc.chunk_index ASC
            """,
            (tweet_id,),
        ).fetchall()
        if not rows:
            raise RuntimeError(f"No bookmark document found for {tweet_id}")
        full_text = "\n\n".join(str(item["text"]) for item in rows if item["text"])
        title = rows[0]["title"] or f"Bookmark {tweet_id}"
        summary = rows[0]["summary"] or ""
        return {
            "document_id": document_id,
            "full_content": f"{title}\n\n{summary}\n\n{full_text}".strip(),
            "source_url": f"https://x.com/i/web/status/{tweet_id}",
            "metadata": {
                "bookmark_tweet_id": tweet_id,
                "chunks": len(rows),
                "source_kinds": sorted({str(item["source_kind"]) for item in rows if item["source_kind"]}),
            },
        }
    finally:
        con.close()
