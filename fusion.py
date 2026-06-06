from __future__ import annotations

from typing import Any, Mapping


DEFAULT_RRF_K = 60
DEFAULT_AUTHORITY_WEIGHTS: dict[str, float] = {
    "mem0-memory": 1.25,
    "filemind-main": 1.0,
    "bookmark-library": 0.75,
}


def _result_key(item: Mapping[str, Any], *, source_id: str, rank: int) -> tuple[str, ...]:
    document_id = str(item.get("document_id") or "").strip()
    if document_id:
        return ("document_id", document_id)

    dataset_id = str(item.get("dataset_id") or source_id).strip() or source_id
    source_path_or_url = str(item.get("source_path_or_url") or "").strip()
    snippet = " ".join(str(item.get("snippet") or "").split())[:160]
    return ("fallback", dataset_id, source_path_or_url, snippet, str(rank))


def weighted_rrf_fuse(
    per_source_results: Mapping[str, list[dict[str, Any]]],
    *,
    limit: int | None = None,
    k: int = DEFAULT_RRF_K,
    authority_weights: Mapping[str, float] | None = None,
) -> list[dict[str, Any]]:
    weights = dict(DEFAULT_AUTHORITY_WEIGHTS)
    if authority_weights:
        for source_id, weight in authority_weights.items():
            weights[str(source_id)] = float(weight)

    merged: dict[tuple[str, ...], dict[str, Any]] = {}
    for source_id, ranked_items in per_source_results.items():
        source_weight = float(weights.get(source_id, 1.0))
        for rank, raw_item in enumerate(ranked_items, start=1):
            item = dict(raw_item)
            key = _result_key(item, source_id=source_id, rank=rank)
            contribution = source_weight * (1.0 / (k + rank))
            original_score = float(item.get("score", 0.0))

            existing = merged.get(key)
            if existing is None:
                merged[key] = {
                    "item": item,
                    "fusion_score": contribution,
                    "best_rank": rank,
                    "best_original_score": original_score,
                    "sources": [
                        {
                            "source_id": source_id,
                            "rank": rank,
                            "weight": source_weight,
                            "original_score": original_score,
                            "contribution": contribution,
                        }
                    ],
                }
                continue

            existing["fusion_score"] += contribution
            existing["best_rank"] = min(int(existing["best_rank"]), rank)
            if original_score > float(existing["best_original_score"]):
                existing["item"] = item
                existing["best_original_score"] = original_score
            existing["sources"].append(
                {
                    "source_id": source_id,
                    "rank": rank,
                    "weight": source_weight,
                    "original_score": original_score,
                    "contribution": contribution,
                }
            )

    fused: list[dict[str, Any]] = []
    ordered = sorted(
        merged.values(),
        key=lambda item: (
            float(item["fusion_score"]),
            -int(item["best_rank"]),
            float(item["best_original_score"]),
            str(item["item"].get("document_id", "")),
        ),
        reverse=True,
    )
    for entry in ordered:
        item = dict(entry["item"])
        metadata = dict(item.get("metadata") or {})
        metadata["fusion"] = {
            "strategy": "weighted_rrf",
            "k": k,
            "sources": entry["sources"],
        }
        item["metadata"] = metadata
        item["fusion_score"] = round(float(entry["fusion_score"]), 8)
        fused.append(item)

    if limit is not None:
        return fused[: max(0, int(limit))]
    return fused
