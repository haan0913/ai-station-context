from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
from qdrant_client import QdrantClient


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from context_config import CONTEXT_CACHE_DIR, CONTEXT_CONFIG_DIR, ensure_context_dirs, resolve_bookmark_db_path  # noqa: E402
from context_service import ContextService  # noqa: E402
from operations import get_backup_settings, query_operator_status  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Create a restorable backup for the canonical AI_STATION context layer.")
    parser.add_argument("--label", default="manual")
    parser.add_argument("--backup-root", type=Path)
    parser.add_argument("--keep-remote-snapshots", action="store_true")
    return parser


def _slugify(text: str) -> str:
    safe = "".join(ch.lower() if ch.isalnum() else "-" for ch in text.strip())
    while "--" in safe:
        safe = safe.replace("--", "-")
    return safe.strip("-") or "backup"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_context_config(target_dir: Path) -> list[str]:
    copied: list[str] = []
    target_dir.mkdir(parents=True, exist_ok=True)
    for path in sorted(CONTEXT_CONFIG_DIR.glob("*.json")):
        destination = target_dir / path.name
        shutil.copy2(path, destination)
        copied.append(str(destination))
    return copied


def _copy_cached_packages(target_dir: Path) -> list[str]:
    copied: list[str] = []
    target_dir.mkdir(parents=True, exist_ok=True)
    for path in sorted(CONTEXT_CACHE_DIR.glob("context_package.*.json")):
        destination = target_dir / path.name
        shutil.copy2(path, destination)
        copied.append(str(destination))
    return copied


def _download_snapshot(url: str, destination: Path, expected_checksum: str | None) -> dict[str, Any]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with requests.get(url, timeout=120, stream=True) as response:
        response.raise_for_status()
        with destination.open("wb") as handle:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    handle.write(chunk)

    actual_checksum = _sha256_file(destination)
    payload = {
        "path": str(destination),
        "size_bytes": destination.stat().st_size,
        "checksum_expected": expected_checksum,
        "checksum_actual": actual_checksum,
        "checksum_ok": bool(expected_checksum) and actual_checksum == expected_checksum if expected_checksum else True,
    }
    if not payload["checksum_ok"]:
        raise RuntimeError(f"Snapshot checksum mismatch for {destination}")
    return payload


def create_backup(*, label: str, backup_root: Path | None = None, keep_remote_snapshots: bool = False) -> dict[str, Any]:
    ensure_context_dirs()
    backup_settings = get_backup_settings()
    backup_root = (backup_root or Path(str(backup_settings.get("backup_root", "")))).resolve()
    if not backup_root:
        raise RuntimeError("Backup root was not configured.")

    timestamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    backup_dir = backup_root / f"{timestamp}-{_slugify(label)}"
    backup_dir.mkdir(parents=True, exist_ok=True)

    service = ContextService()
    package = service.build_context_package(agent_id="context-backup", session_mode="automation", profile="base")
    operator_status = query_operator_status()
    bookmark_db_path = resolve_bookmark_db_path()
    bookmark_backup_path = backup_dir / "bookmarks" / bookmark_db_path.name
    bookmark_backup_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(bookmark_db_path, bookmark_backup_path)

    config_files = _copy_context_config(backup_dir / "config")
    cached_packages = _copy_cached_packages(backup_dir / "cache")

    qdrant_url = str(package.get("readiness", {}).get("filemind-main", {}).get("qdrant_url") or "")
    if not qdrant_url:
        raise RuntimeError("Shared Qdrant URL was not available in the context package.")

    client = QdrantClient(url=qdrant_url)
    snapshots: list[dict[str, Any]] = []
    try:
        for collection_name in list(backup_settings.get("collections", [])):
            description = client.create_snapshot(str(collection_name), wait=True)
            if description is None:
                raise RuntimeError(f"Snapshot creation returned no description for {collection_name}")
            snapshot_name = str(description.name)
            snapshot_url = f"{qdrant_url.rstrip('/')}/collections/{collection_name}/snapshots/{snapshot_name}"
            target_path = backup_dir / "snapshots" / str(collection_name) / snapshot_name
            download = _download_snapshot(snapshot_url, target_path, getattr(description, "checksum", None))
            snapshots.append(
                {
                    "collection": str(collection_name),
                    "snapshot_name": snapshot_name,
                    "snapshot_url": snapshot_url,
                    "relative_path": str(target_path.relative_to(backup_dir)).replace("\\", "/"),
                    "size_bytes": int(getattr(description, "size", 0) or 0),
                    "checksum": getattr(description, "checksum", None),
                    "download": download,
                }
            )
            if not keep_remote_snapshots:
                client.delete_snapshot(str(collection_name), snapshot_name, wait=True)
    finally:
        client.close()

    manifest = {
        "backup_version": "2026-04-15.context-backup.v1",
        "label": label,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "backup_dir": str(backup_dir),
        "operator_status": operator_status,
        "context_versions": {
            "manifest_version": package.get("manifest_version"),
            "policy_version": package.get("policy_version"),
            "service_snapshot_version": package.get("service_snapshot_version"),
            "plan_contract_version": package.get("plan_alignment", {}).get("contract_version"),
        },
        "bookmark_db": {
            "source_path": str(bookmark_db_path),
            "backup_path": str(bookmark_backup_path),
        },
        "config_files": config_files,
        "cached_packages": cached_packages,
        "snapshots": snapshots,
    }
    manifest_path = backup_dir / "backup_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    manifest["manifest_path"] = str(manifest_path)
    return manifest


def main() -> int:
    args = build_parser().parse_args()
    manifest = create_backup(
        label=args.label,
        backup_root=args.backup_root.resolve() if args.backup_root else None,
        keep_remote_snapshots=args.keep_remote_snapshots,
    )
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
