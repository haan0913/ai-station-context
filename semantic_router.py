from __future__ import annotations

import math
import threading
from typing import Any


SEMANTIC_SINGLE_DATASET_THRESHOLD = 0.55
SEMANTIC_MULTI_DATASET_THRESHOLD = 0.35
SEMANTIC_ROUTER_MODEL = "all-MiniLM-L6-v2"

_STOPWORDS = {
    "a",
    "about",
    "an",
    "and",
    "for",
    "how",
    "i",
    "in",
    "is",
    "my",
    "of",
    "on",
    "or",
    "the",
    "to",
    "what",
    "where",
    "which",
}

ROUTE_EXEMPLARS: dict[str, list[str]] = {
    "memory": [
        "what did we decide about the gateway architecture",
        "remind me of my preferences for file retrieval",
        "what workflow rule did we settle on last session",
        "what do you know about our past decisions on qdrant",
        "recall the shared memory about supervisor safety",
    ],
    "workspace": [
        "where is the readme for the context service",
        "find the config file for qdrant",
        "show me the gateway code for semantic search",
        "open the handoff document in the workspace",
        "which file contains the routing logic",
    ],
    "research": [
        "find the bookmark about retrieval ranking",
        "search saved research on supervisor agents",
        "look up the paper I bookmarked about hybrid search",
        "show the x thread about qdrant fusion",
        "find reference material on semantic routing",
    ],
}


def _tokenize(text: str) -> set[str]:
    cleaned = "".join(char.lower() if char.isalnum() else " " for char in text)
    return {
        token
        for token in cleaned.split()
        if token and token not in _STOPWORDS and len(token) > 2
    }


def _cosine_similarity(left: list[float], right: list[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(a * a for a in left))
    right_norm = math.sqrt(sum(b * b for b in right))
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0
    return dot / (left_norm * right_norm)


class SemanticRouter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._encoder = None
        self._index: list[dict[str, Any]] | None = None
        self._backend = "token_overlap"
        self._backend_error: str | None = None

    def route(self, query: str) -> dict[str, Any]:
        query = query.strip()
        if not query:
            return {
                "label": "workspace",
                "confidence": 0.0,
                "matched_exemplar": None,
                "backend": self._backend,
                "status": "empty-query",
            }

        try:
            return self._route_with_embeddings(query)
        except Exception as exc:
            self._backend = "token_overlap"
            self._backend_error = str(exc)
            payload = self._route_with_token_overlap(query)
            payload["status"] = "fallback"
            payload["backend_error"] = str(exc)
            return payload

    def _route_with_embeddings(self, query: str) -> dict[str, Any]:
        with self._lock:
            if self._encoder is None or self._index is None:
                from sentence_transformers import SentenceTransformer

                encoder = SentenceTransformer(SEMANTIC_ROUTER_MODEL, device="cpu")
                index: list[dict[str, Any]] = []
                for label, exemplars in ROUTE_EXEMPLARS.items():
                    embeddings = encoder.encode(exemplars, normalize_embeddings=True)
                    for exemplar, embedding in zip(exemplars, embeddings):
                        index.append(
                            {
                                "label": label,
                                "exemplar": exemplar,
                                "embedding": [float(value) for value in embedding],
                            }
                        )
                self._encoder = encoder
                self._index = index
                self._backend = "sentence_transformers"
                self._backend_error = None

        query_embedding = self._encoder.encode([query], normalize_embeddings=True)[0]
        ranked: list[dict[str, Any]] = []
        for item in self._index or []:
            similarity = _cosine_similarity(list(query_embedding), item["embedding"])
            ranked.append(
                {
                    "label": item["label"],
                    "exemplar": item["exemplar"],
                    "score": max(0.0, float(similarity)),
                }
            )
        ranked.sort(key=lambda item: float(item["score"]), reverse=True)
        best = ranked[0]
        second_score = float(ranked[1]["score"]) if len(ranked) > 1 else 0.0
        confidence = round(max(0.0, min(1.0, float(best["score"]) + max(0.0, (float(best["score"]) - second_score) * 0.25))), 4)
        return {
            "label": best["label"],
            "confidence": confidence,
            "matched_exemplar": best["exemplar"],
            "backend": self._backend,
            "status": "ok",
        }

    def _route_with_token_overlap(self, query: str) -> dict[str, Any]:
        query_tokens = _tokenize(query)
        best_label = "workspace"
        best_exemplar: str | None = None
        best_score = 0.0
        for label, exemplars in ROUTE_EXEMPLARS.items():
            for exemplar in exemplars:
                exemplar_tokens = _tokenize(exemplar)
                if not query_tokens or not exemplar_tokens:
                    overlap = 0.0
                else:
                    overlap = len(query_tokens & exemplar_tokens) / len(query_tokens | exemplar_tokens)
                if overlap > best_score:
                    best_score = overlap
                    best_label = label
                    best_exemplar = exemplar
        return {
            "label": best_label,
            "confidence": round(best_score, 4),
            "matched_exemplar": best_exemplar,
            "backend": self._backend,
        }
