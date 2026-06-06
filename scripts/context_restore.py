from __future__ import annotations

import argparse
import datetime as dt
import functools
import http.server
import json
import sqlite3
import shutil
import socketserver
import subprocess
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from qdrant_client import QdrantClient
from qdrant_client.http.models import SnapshotPriority


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from context_config import ensure_context_dirs, load_context_json, resolve_bookmark_db_path  # noqa: E402
from context_service import ContextService  # noqa: E402
from operations import get_backup_settings, get_context_http_settings, query_operator_status  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Restore a previously created canonical AI_STATION context backup.")
    parser.add_argument("--backup-dir", type=Path)
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument("--drill", action="store_true")
    parser.add_argument("--http-port", type=int)
    parser.add_argument("--recovery-base-url")
    parser.add_argument("--skip-bookmark-db", action="store_true")
    parser.add_argument("--skip-qdrant", action="store_true")
    return parser


def _load_manifest(backup_dir: Path) -> dict[str, Any]:
    manifest_path = backup_dir / "backup_manifest.json"
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise RuntimeError(f"Invalid backup manifest at {manifest_path}")
    payload["manifest_path"] = str(manifest_path)
    return payload


def _latest_backup_dir() -> Path:
    backup_root = Path(str(get_backup_settings().get("backup_root", ""))).resolve()
    candidates = sorted((path for path in backup_root.iterdir() if path.is_dir()), key=lambda path: path.stat().st_mtime, reverse=True)
    if not candidates:
        raise RuntimeError(f"No backup directories were found under {backup_root}")
    return candidates[0]


def verify_backup(backup_dir: Path) -> dict[str, Any]:
    manifest = _load_manifest(backup_dir)
    problems: list[str] = []
    bookmark_backup = Path(str(manifest.get("bookmark_db", {}).get("backup_path", "")))
    if not bookmark_backup.exists():
        problems.append(f"Bookmark backup file missing: {bookmark_backup}")
    for snapshot in manifest.get("snapshots", []):
        snapshot_path = backup_dir / str(snapshot.get("relative_path", ""))
        if not snapshot_path.exists():
            problems.append(f"Snapshot file missing: {snapshot_path}")
    return {
        "status": "ok" if not problems else "failed",
        "backup_dir": str(backup_dir),
        "manifest_path": manifest.get("manifest_path"),
        "problems": problems,
        "snapshot_count": len(manifest.get("snapshots", [])),
    }


@contextmanager
def _serve_directory(directory: Path, port: int) -> Iterator[str]:
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(directory))
    with socketserver.TCPServer(("127.0.0.1", port), handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{port}"
        finally:
            httpd.shutdown()
            thread.join(timeout=5)


def _run_powershell(script_name: str) -> None:
    script = PROJECT_ROOT / "scripts" / script_name
    completed = subprocess.run(
        ["powershell.exe", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError((completed.stderr or completed.stdout or "").strip() or f"{script_name} failed")


def _sqlite_integrity_check(path: Path) -> dict[str, Any]:
    connection = sqlite3.connect(path)
    try:
        row = connection.execute("PRAGMA integrity_check").fetchone()
    finally:
        connection.close()
    result = str(row[0]) if row else "unknown"
    return {
        "path": str(path),
        "result": result,
        "ok": result.lower() == "ok",
    }


def run_restore_drill(
    backup_dir: Path,
    *,
    http_port: int | None,
    recovery_base_url: str | None,
    skip_bookmark_db: bool,
    skip_qdrant: bool,
) -> dict[str, Any]:
    ensure_context_dirs()
    verification = verify_backup(backup_dir)
    if verification["status"] != "ok":
        return verification

    manifest = _load_manifest(backup_dir)
    backup_settings = get_backup_settings()
    http_port = int(http_port or backup_settings.get("http_server_port", 8765))
    qdrant_url = str(load_context_json("services.json").get("services", {}).get("qdrant-shared", {}).get("url", ""))
    if not qdrant_url and not skip_qdrant:
        raise RuntimeError("Shared Qdrant URL was not configured in services.json")

    timestamp = dt.datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    drill_root = ensure_context_dirs().data_dir / "restore-drills" / timestamp
    drill_root.mkdir(parents=True, exist_ok=True)

    payload: dict[str, Any] = {
        "status": "ok",
        "backup_dir": str(backup_dir),
        "drill_dir": str(drill_root),
        "bookmark_db": None,
        "qdrant_collections": [],
        "cleanup": {"deleted_collections": []},
        "failures": [],
    }

    if not skip_bookmark_db:
        bookmark_backup = Path(str(manifest.get("bookmark_db", {}).get("backup_path", "")))
        bookmark_drill = drill_root / "bookmarks" / bookmark_backup.name
        bookmark_drill.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(bookmark_backup, bookmark_drill)
        payload["bookmark_db"] = _sqlite_integrity_check(bookmark_drill)
        if not payload["bookmark_db"]["ok"]:
            payload["failures"].append("Bookmark restore drill failed SQLite integrity check.")

    restored_collections: list[str] = []
    client: QdrantClient | None = None
    try:
        if not skip_qdrant:
            client = QdrantClient(url=qdrant_url, timeout=300)
            with _serve_directory(backup_dir, http_port) as served_base_url:
                snapshot_base = recovery_base_url or served_base_url
                for snapshot in manifest.get("snapshots", []):
                    source_collection = str(snapshot.get("collection"))
                    drill_collection = f"restore_drill_{timestamp}_{source_collection}".replace("-", "_")
                    relative_path = str(snapshot.get("relative_path", "")).replace("\\", "/")
                    location = f"{snapshot_base.rstrip('/')}/{relative_path}"
                    client.recover_snapshot(
                        drill_collection,
                        location=location,
                        checksum=snapshot.get("download", {}).get("checksum_actual"),
                        priority=SnapshotPriority.SNAPSHOT,
                        wait=True,
                    )
                    restored_collections.append(drill_collection)
                    restored_count = int(client.count(drill_collection, exact=True).count)
                    source_count = int(client.count(source_collection, exact=True).count)
                    count_match = restored_count == source_count and restored_count > 0
                    if not count_match:
                        payload["failures"].append(
                            f"Restore drill count mismatch for {source_collection}: restored={restored_count}, source={source_count}"
                        )
                    payload["qdrant_collections"].append(
                        {
                            "source_collection": source_collection,
                            "drill_collection": drill_collection,
                            "restored_count": restored_count,
                            "source_count": source_count,
                            "count_match": count_match,
                        }
                    )
    finally:
        if client is not None:
            for collection_name in restored_collections:
                try:
                    client.delete_collection(collection_name, timeout=30)
                    payload["cleanup"]["deleted_collections"].append(collection_name)
                except Exception as exc:
                    payload["failures"].append(f"Failed to delete drill collection {collection_name}: {exc}")
            client.close()

    payload["status"] = "ok" if not payload["failures"] else "failed"
    report_path = drill_root / "restore_drill_report.json"
    report_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    payload["report_path"] = str(report_path)
    return payload


def restore_backup(
    backup_dir: Path,
    *,
    verify_only: bool,
    http_port: int | None,
    recovery_base_url: str | None,
    skip_bookmark_db: bool,
    skip_qdrant: bool,
) -> dict[str, Any]:
    ensure_context_dirs()
    verification = verify_backup(backup_dir)
    if verify_only or verification["status"] != "ok":
        return verification

    manifest = _load_manifest(backup_dir)
    backup_settings = get_backup_settings()
    http_port = int(http_port or backup_settings.get("http_server_port", 8765))
    operator_status = query_operator_status()
    was_running = bool(operator_status.get("http", {}).get("health_ok"))
    if was_running:
        _run_powershell("stop_mcp_server.ps1")

    restored: dict[str, Any] = {
        "status": "ok",
        "backup_dir": str(backup_dir),
        "bookmark_db_restored": False,
        "qdrant_collections_restored": [],
    }

    try:
        if not skip_bookmark_db:
            bookmark_backup = Path(str(manifest.get("bookmark_db", {}).get("backup_path", "")))
            bookmark_target = resolve_bookmark_db_path()
            bookmark_target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(bookmark_backup, bookmark_target)
            restored["bookmark_db_restored"] = True

        if not skip_qdrant:
            qdrant_url = str(load_context_json("services.json").get("services", {}).get("qdrant-shared", {}).get("url", ""))
            if not qdrant_url:
                raise RuntimeError("Shared Qdrant URL was not configured in services.json")
            client = QdrantClient(url=qdrant_url, timeout=300)
            base_url_override = recovery_base_url or str(backup_settings.get("host_recovery_base_url", f"http://127.0.0.1:{http_port}"))
            with _serve_directory(backup_dir, http_port) as served_base_url:
                snapshot_base = base_url_override or served_base_url
                for snapshot in manifest.get("snapshots", []):
                    relative_path = str(snapshot.get("relative_path", "")).replace("\\", "/")
                    location = f"{snapshot_base.rstrip('/')}/{relative_path}"
                    client.recover_snapshot(
                        str(snapshot.get("collection")),
                        location=location,
                        checksum=snapshot.get("download", {}).get("checksum_actual"),
                        priority=SnapshotPriority.SNAPSHOT,
                        wait=True,
                    )
                    restored["qdrant_collections_restored"].append(str(snapshot.get("collection")))
            client.close()
    finally:
        if was_running:
            _run_powershell("start_mcp_server.ps1")

    restored["post_restore_health"] = ContextService().get_health_summary()
    return restored


def main() -> int:
    args = build_parser().parse_args()
    backup_dir = args.backup_dir.resolve() if args.backup_dir else _latest_backup_dir()
    if args.verify_only and args.drill:
        raise RuntimeError("--verify-only and --drill cannot be used together.")
    if args.drill:
        result = run_restore_drill(
            backup_dir,
            http_port=args.http_port,
            recovery_base_url=args.recovery_base_url,
            skip_bookmark_db=args.skip_bookmark_db,
            skip_qdrant=args.skip_qdrant,
        )
    else:
        result = restore_backup(
            backup_dir,
            verify_only=args.verify_only,
            http_port=args.http_port,
            recovery_base_url=args.recovery_base_url,
            skip_bookmark_db=args.skip_bookmark_db,
            skip_qdrant=args.skip_qdrant,
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
