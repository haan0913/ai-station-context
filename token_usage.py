from __future__ import annotations

import json
import math
import os
from functools import lru_cache
from pathlib import Path
from typing import Any


DEFAULT_USAGE_MAX_CHARS = int(os.environ.get("AI_STATION_CONTEXT_USAGE_MAX_CHARS", "200000"))
DEFAULT_TOKENIZER_MODEL = os.environ.get("AI_STATION_CONTEXT_TOKENIZER_MODEL", "cl100k_base")
DEFAULT_TOKENIZER_JSON = os.environ.get("AI_STATION_CONTEXT_TOKENIZER_JSON")
HF_CACHE = Path(os.environ.get("HF_HOME", str(Path.home() / ".cache" / "huggingface"))) / "hub"


def _json_payload_text(payload: Any, *, max_chars: int = DEFAULT_USAGE_MAX_CHARS) -> tuple[str, bool, int]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    original_chars = len(text)
    if original_chars <= max_chars:
        return text, False, original_chars
    half = max_chars // 2
    return text[:half] + text[-(max_chars - half) :], True, original_chars


def _find_local_tokenizer_json() -> Path | None:
    if DEFAULT_TOKENIZER_JSON:
        path = Path(DEFAULT_TOKENIZER_JSON)
        if path.exists():
            return path

    candidates = sorted(
        HF_CACHE.glob("models--BAAI--bge-m3/snapshots/*/tokenizer.json"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if candidates:
        return candidates[0]

    candidates = sorted(HF_CACHE.glob("models--*/snapshots/*/tokenizer.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    return candidates[0] if candidates else None


@lru_cache(maxsize=1)
def _load_token_counter() -> tuple[str, str, Any] | None:
    """Return a cached real tokenizer backend when one is available."""

    try:
        import tiktoken  # type: ignore

        encoding = tiktoken.get_encoding(DEFAULT_TOKENIZER_MODEL)
        return ("tiktoken", DEFAULT_TOKENIZER_MODEL, encoding)
    except Exception:
        pass

    tokenizer_json = _find_local_tokenizer_json()
    if tokenizer_json is not None:
        try:
            from tokenizers import Tokenizer  # type: ignore

            tokenizer = Tokenizer.from_file(str(tokenizer_json))
            return ("tokenizers", str(tokenizer_json), tokenizer)
        except Exception:
            pass
    return None


def count_tokens(text: str) -> dict[str, Any]:
    backend = _load_token_counter()
    if backend is None:
        return {
            "tokens": max(1, math.ceil(len(text) / 4)),
            "method": "chars_per_4_fallback",
            "exact": False,
        }

    kind, name, tokenizer = backend
    if kind == "tiktoken":
        tokens = len(tokenizer.encode(text))
    else:
        tokens = len(tokenizer.encode(text).ids)
    return {
        "tokens": max(1, int(tokens)),
        "method": kind,
        "tokenizer": name,
        "exact": True,
    }


def measure_payload_usage(payload: Any, *, max_chars: int = DEFAULT_USAGE_MAX_CHARS) -> dict[str, Any]:
    text, truncated, original_chars = _json_payload_text(payload, max_chars=max_chars)
    usage = count_tokens(text)
    usage.update(
        {
            "characters_counted": len(text),
            "characters_original": original_chars,
            "measurement_truncated": truncated,
        }
    )
    return usage
