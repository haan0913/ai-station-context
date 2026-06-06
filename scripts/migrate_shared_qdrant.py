from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from qdrant_client import QdrantClient, models


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

AI_STATION_ROOT = Path("C:/AI_STATION")
if str(AI_STATION_ROOT) not in sys.path:
    sys.path.insert(0, str(AI_STATION_ROOT))

XMCP_ROOT = AI_STATION_ROOT / "projects" / "repos" / "xmcp"
if str(XMCP_ROOT) not in sys.path:
    sys.path.insert(0, str(XMCP_ROOT))

from bookmark_semantic import DEFAULT_COLLECTION_NAME  # noqa: E402
from context_config import load_context_json, resolve_bookmark_qdrant_path  # noqa: E402
from filemind.config import config as filemind_config  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Migrate local FileMind and bookmark Qdrant collections into shared Qdrant.")
    parser.add_argument(
        "--target-url",
        default=load_context_json("services.json").get("services", {}).get("qdrant-shared", {}).get("url", "http://127.0.0.1:6333"),
    )
    parser.add_argument("--batch-size", type=int, default=512)
    return parser


def _filemind_local_path() -> Path:
    return Path(filemind_config.qdrant_path)


def _ensure_collection(source: QdrantClient, target: QdrantClient, collection_name: str) -> None:
    if target.collection_exists(collection_name):
        return

    info = source.get_collection(collection_name)
    target.create_collection(
        collection_name=collection_name,
        vectors_config=info.config.params.vectors,
        sparse_vectors_config=info.config.params.sparse_vectors,
        on_disk_payload=info.config.params.on_disk_payload,
    )

    for field_name, field_schema in (info.payload_schema or {}).items():
        target.create_payload_index(collection_name=collection_name, field_name=field_name, field_schema=field_schema)

    if collection_name == str(filemind_config.qdrant_collection):
        target.create_payload_index(
            collection_name=collection_name,
            field_name="file_id",
            field_schema=models.PayloadSchemaType.KEYWORD,
        )
        target.create_payload_index(
            collection_name=collection_name,
            field_name="file_type",
            field_schema=models.PayloadSchemaType.KEYWORD,
        )
        target.create_payload_index(
            collection_name=collection_name,
            field_name="category",
            field_schema=models.PayloadSchemaType.KEYWORD,
        )
        target.create_payload_index(
            collection_name=collection_name,
            field_name="content",
            field_schema=models.TextIndexParams(
                type="text",
                tokenizer=models.TokenizerType.WORD,
                min_token_len=2,
                max_token_len=30,
                lowercase=True,
            ),
        )


def _copy_collection(source: QdrantClient, target: QdrantClient, collection_name: str, batch_size: int) -> dict[str, Any]:
    _ensure_collection(source, target, collection_name)
    transferred = 0
    offset: int | str | None = None
    while True:
        records, next_offset = source.scroll(
            collection_name=collection_name,
            limit=batch_size,
            offset=offset,
            with_payload=True,
            with_vectors=True,
        )
        if not records:
            break
        target.upsert(
            collection_name=collection_name,
            points=[
                models.PointStruct(id=record.id, vector=record.vector, payload=record.payload)
                for record in records
            ],
        )
        transferred += len(records)
        if next_offset is None:
            break
        offset = next_offset

    target_points = target.get_collection(collection_name).points_count or 0
    source_points = source.get_collection(collection_name).points_count or 0
    return {
        "collection": collection_name,
        "source_points": int(source_points),
        "target_points": int(target_points),
        "transferred": transferred,
        "verified": int(source_points) == int(target_points),
    }


def _dataset_sources() -> list[tuple[str, Path]]:
    return [
        (str(filemind_config.qdrant_collection), _filemind_local_path()),
        (DEFAULT_COLLECTION_NAME, resolve_bookmark_qdrant_path()),
    ]


def main() -> int:
    args = build_parser().parse_args()
    target = QdrantClient(url=args.target_url)
    results: list[dict[str, Any]] = []
    try:
        for collection_name, local_path in _dataset_sources():
            source = QdrantClient(path=str(local_path))
            try:
                results.append(_copy_collection(source, target, collection_name, args.batch_size))
            finally:
                source.close()
    finally:
        target.close()

    print(json.dumps({"target_url": args.target_url, "collections": results}, ensure_ascii=False, indent=2))
    return 0 if all(item.get("verified") for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
