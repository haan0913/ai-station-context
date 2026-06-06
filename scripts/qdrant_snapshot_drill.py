from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
from qdrant_client import QdrantClient


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from context_config import AI_STATION_ROOT, load_context_json  # noqa: E402
from operations import get_backup_settings  # noqa: E402


DEFAULT_ARTIFACT_ROOT = AI_STATION_ROOT / "projects" / "native_desktop" / "qdrant_migration_drill"
DEFAULT_NATIVE_QDRANT = (
    AI_STATION_ROOT / "projects" / "native_desktop" / "qdrant_sidecar_spike" / "bin" / "qdrant.exe"
)


def build_parser() -> argparse.ArgumentParser:
    services = load_context_json("services.json").get("services", {})
    qdrant_url = str(services.get("qdrant-shared", {}).get("url", "http://127.0.0.1:6333"))
    parser = argparse.ArgumentParser(
        description=(
            "Create Qdrant collection snapshots and prove they restore into an isolated native "
            "Qdrant sidecar without rewriting live collections."
        )
    )
    parser.add_argument("--label", default="task1784-qdrant-migration-drill")
    parser.add_argument("--source-url", default=qdrant_url)
    parser.add_argument("--collection", dest="collections", action="append")
    parser.add_argument("--artifact-root", type=Path, default=DEFAULT_ARTIFACT_ROOT)
    parser.add_argument("--native-qdrant", type=Path, default=DEFAULT_NATIVE_QDRANT)
    parser.add_argument("--isolated-http-port", type=int, default=6335)
    parser.add_argument("--isolated-grpc-port", type=int, default=6336)
    parser.add_argument("--startup-timeout-seconds", type=int, default=60)
    parser.add_argument("--restore-method", choices=("startup", "upload"), default="startup")
    parser.add_argument("--keep-remote-snapshots", action="store_true")
    parser.add_argument("--keep-isolated-storage", action="store_true")
    return parser


def _slugify(text: str) -> str:
    safe = "".join(ch.lower() if ch.isalnum() else "-" for ch in text.strip())
    while "--" in safe:
        safe = safe.replace("--", "-")
    return safe.strip("-") or "drill"


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _request_json(method: str, url: str, **kwargs: Any) -> dict[str, Any]:
    response = requests.request(method, url, timeout=kwargs.pop("timeout", 30), **kwargs)
    response.raise_for_status()
    payload = response.json()
    return payload if isinstance(payload, dict) else {"value": payload}


def _port_has_listener(port: int, host: str = "127.0.0.1") -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def _write_isolated_config(run_dir: Path, *, http_port: int, grpc_port: int) -> Path:
    storage_path = run_dir / "isolated_storage"
    snapshots_path = run_dir / "isolated_qdrant_snapshots"
    config_path = run_dir / "isolated-qdrant-config.yaml"
    config_path.write_text(
        "\n".join(
            [
                "log_level: INFO",
                "storage:",
                f"  storage_path: {storage_path.as_posix()}",
                f"  snapshots_path: {snapshots_path.as_posix()}",
                "service:",
                "  host: 127.0.0.1",
                f"  http_port: {http_port}",
                f"  grpc_port: {grpc_port}",
                "  enable_cors: true",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return config_path


def _snapshot_cli_argument(snapshot_path: Path, target_collection: str, *, cwd: Path) -> str:
    try:
        snapshot_argument_path = snapshot_path.resolve().relative_to(cwd.resolve()).as_posix()
    except ValueError:
        snapshot_argument_path = snapshot_path.as_posix()
    return f"{snapshot_argument_path}:{target_collection}"


def _start_isolated_qdrant(
    native_qdrant: Path,
    config_path: Path,
    *,
    http_port: int,
    grpc_port: int,
    startup_timeout_seconds: int,
    startup_snapshots: list[tuple[Path, str]] | None = None,
) -> tuple[subprocess.Popen[str], dict[str, Any]]:
    if not native_qdrant.exists():
        raise RuntimeError(f"Native qdrant executable not found: {native_qdrant}")
    for port in (http_port, grpc_port):
        if _port_has_listener(port):
            raise RuntimeError(f"Refusing isolated restore drill because port {port} already has a listener.")

    log_dir = config_path.parent / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    stdout_path = log_dir / "isolated-qdrant-stdout.log"
    stderr_path = log_dir / "isolated-qdrant-stderr.log"
    stdout_handle = stdout_path.open("a", encoding="utf-8")
    stderr_handle = stderr_path.open("a", encoding="utf-8")
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        command = [str(native_qdrant), "--config-path", str(config_path), "--disable-telemetry"]
        for snapshot_path, target_collection in startup_snapshots or []:
            command.extend(["--snapshot", _snapshot_cli_argument(snapshot_path, target_collection, cwd=config_path.parent)])
        process: subprocess.Popen[str] = subprocess.Popen(
            command,
            cwd=str(config_path.parent),
            stdout=stdout_handle,
            stderr=stderr_handle,
            text=True,
            creationflags=creationflags,
        )
    finally:
        stdout_handle.close()
        stderr_handle.close()

    ready_url = f"http://127.0.0.1:{http_port}/readyz"
    deadline = time.time() + max(1, startup_timeout_seconds)
    last_error: str | None = None
    while time.time() < deadline:
        if process.poll() is not None:
            last_error = f"isolated qdrant exited with {process.returncode}"
            break
        try:
            response = requests.get(ready_url, timeout=2)
            if response.status_code == 200:
                return process, {
                    "status": "ready",
                    "pid": process.pid,
                    "ready_url": ready_url,
                    "command": command,
                    "stdout_log": str(stdout_path),
                    "stderr_log": str(stderr_path),
                }
            last_error = f"readyz HTTP {response.status_code}"
        except requests.RequestException as exc:
            last_error = str(exc)
        time.sleep(1)

    _stop_process_tree(process)
    raise RuntimeError(f"Isolated Qdrant did not become ready on {ready_url}: {last_error}")


def _stop_process_tree(process: subprocess.Popen[str]) -> dict[str, Any]:
    if process.poll() is not None:
        return {"pid": process.pid, "status": "already-exited", "returncode": process.returncode}
    if sys.platform.startswith("win"):
        completed = subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            capture_output=True,
            text=True,
            check=False,
        )
        return {
            "pid": process.pid,
            "status": "taskkill",
            "returncode": completed.returncode,
            "stdout": completed.stdout.strip(),
            "stderr": completed.stderr.strip(),
        }
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)
    return {"pid": process.pid, "status": "terminated", "returncode": process.returncode}


def _safe_remove_tree(path: Path, *, root: Path) -> bool:
    resolved_path = path.resolve()
    resolved_root = root.resolve()
    if resolved_path == resolved_root or resolved_root not in resolved_path.parents:
        raise RuntimeError(f"Refusing to remove path outside drill root: {resolved_path}")
    if not resolved_path.exists():
        return False
    shutil.rmtree(resolved_path)
    return True


def _download_snapshot(url: str, destination: Path, expected_checksum: str | None) -> dict[str, Any]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with requests.get(url, timeout=300, stream=True) as response:
        response.raise_for_status()
        with destination.open("wb") as handle:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    handle.write(chunk)
    actual_checksum = _sha256_file(destination)
    checksum_ok = actual_checksum == expected_checksum if expected_checksum else True
    if not checksum_ok:
        raise RuntimeError(f"Snapshot checksum mismatch for {destination}")
    return {
        "path": str(destination),
        "relative_path": "",
        "size_bytes": destination.stat().st_size,
        "checksum_expected": expected_checksum,
        "checksum_actual": actual_checksum,
        "checksum_ok": checksum_ok,
    }


def _get_aliases(qdrant_url: str) -> list[dict[str, Any]]:
    try:
        payload = _request_json("GET", f"{qdrant_url.rstrip('/')}/aliases")
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            return []
        raise
    result = payload.get("result", {})
    aliases = result.get("aliases", []) if isinstance(result, dict) else []
    return [item for item in aliases if isinstance(item, dict)]


def _upload_snapshot(isolated_url: str, collection_name: str, snapshot_path: Path, checksum: str) -> dict[str, Any]:
    upload_url = f"{isolated_url.rstrip('/')}/collections/{collection_name}/snapshots/upload"
    with snapshot_path.open("rb") as handle:
        response = requests.post(
            upload_url,
            params={"wait": "true", "priority": "snapshot", "checksum": checksum},
            files={"snapshot": handle},
            timeout=600,
        )
    response.raise_for_status()
    payload = response.json()
    return payload if isinstance(payload, dict) else {"value": payload}


def _collection_count(client: QdrantClient, collection_name: str) -> int:
    return int(client.count(collection_name=collection_name, exact=True).count)


def run_drill(
    *,
    label: str,
    source_url: str,
    collections: list[str],
    artifact_root: Path,
    native_qdrant: Path,
    isolated_http_port: int,
    isolated_grpc_port: int,
    startup_timeout_seconds: int,
    restore_method: str,
    keep_remote_snapshots: bool,
    keep_isolated_storage: bool,
) -> dict[str, Any]:
    timestamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    run_dir = artifact_root.resolve() / f"{timestamp}-{_slugify(label)}"
    run_dir.mkdir(parents=True, exist_ok=True)
    source_url = source_url.rstrip("/")
    isolated_url = f"http://127.0.0.1:{isolated_http_port}"
    source_client = QdrantClient(url=source_url, timeout=300)
    isolated_client: QdrantClient | None = None
    isolated_process: subprocess.Popen[str] | None = None

    payload: dict[str, Any] = {
        "status": "running",
        "created_at": _now_iso(),
        "task": "178.4",
        "run_dir": str(run_dir),
        "source_url": source_url,
        "isolated_url": isolated_url,
        "restore_method": restore_method,
        "native_qdrant": str(native_qdrant),
        "collections": [],
        "aliases": [],
        "live_mutation_policy": {
            "allowed_live_operations": [
                "create collection snapshots",
                "download snapshot files",
                "delete temporary remote snapshot files unless --keep-remote-snapshots is set",
            ],
            "forbidden_live_operations": ["delete live collections", "rewrite live collections", "restore into live collections"],
        },
        "rollback": {
            "default_provider": "Native qdrant-shared remains the active provider; rollback uses native snapshot/config state.",
            "if_native_cutover_fails": [
                "Stop only the supervised native sidecar process.",
                "Restore the previous native config or quarantine suspect native storage before retrying.",
                r"Run C:\AI_STATION\scripts\start_ai_station_session.cmd or context_ops.py supervisor-start --service qdrant-shared.",
                r"Verify C:\AI_STATION\scripts\check_ai_station_health.ps1 -Json -FailOnError.",
            ],
            "this_drill": "Restores only into isolated native Qdrant storage; no live collection rollback is required.",
        },
        "failures": [],
        "warnings": [],
        "artifacts": {},
    }

    try:
        source_root = _request_json("GET", f"{source_url}/")
        payload["source_qdrant"] = source_root
        payload["aliases"] = _get_aliases(source_url)

        snapshots: list[dict[str, Any]] = []
        try:
            for collection_name in collections:
                source_count = _collection_count(source_client, collection_name)
                description = source_client.create_snapshot(collection_name, wait=True)
                if description is None:
                    raise RuntimeError(f"Snapshot creation returned no description for {collection_name}")
                snapshot_name = str(description.name)
                remote_checksum = getattr(description, "checksum", None)
                snapshot_url = f"{source_url}/collections/{collection_name}/snapshots/{snapshot_name}"
                snapshot_path = run_dir / "snapshots" / collection_name / snapshot_name
                download = _download_snapshot(snapshot_url, snapshot_path, remote_checksum)
                download["relative_path"] = str(snapshot_path.relative_to(run_dir)).replace("\\", "/")
                snapshot_record = {
                    "collection": collection_name,
                    "source_count": source_count,
                    "snapshot_name": snapshot_name,
                    "snapshot_url": snapshot_url,
                    "size_bytes": int(getattr(description, "size", 0) or snapshot_path.stat().st_size),
                    "remote_checksum": remote_checksum,
                    "download": download,
                    "remote_snapshot_deleted": False,
                }
                snapshots.append(snapshot_record)
                if not keep_remote_snapshots:
                    source_client.delete_snapshot(collection_name, snapshot_name, wait=True)
                    snapshot_record["remote_snapshot_deleted"] = True
        finally:
            source_client.close()

        config_path = _write_isolated_config(
            run_dir,
            http_port=isolated_http_port,
            grpc_port=isolated_grpc_port,
        )
        startup_snapshots = [
            (Path(str(snapshot["download"]["path"])), str(snapshot["collection"])) for snapshot in snapshots
        ] if restore_method == "startup" else None
        isolated_process, isolated_status = _start_isolated_qdrant(
            native_qdrant,
            config_path,
            http_port=isolated_http_port,
            grpc_port=isolated_grpc_port,
            startup_timeout_seconds=startup_timeout_seconds,
            startup_snapshots=startup_snapshots,
        )
        payload["isolated_qdrant"] = isolated_status
        isolated_root = _request_json("GET", f"{isolated_url}/")
        payload["isolated_qdrant"]["root"] = isolated_root
        isolated_client = QdrantClient(url=isolated_url, timeout=300)

        alias_by_collection: dict[str, list[str]] = {}
        for alias in payload["aliases"]:
            collection_name = str(alias.get("collection_name", ""))
            alias_name = str(alias.get("alias_name", ""))
            if collection_name and alias_name:
                alias_by_collection.setdefault(collection_name, []).append(alias_name)

        for snapshot in snapshots:
            collection_name = str(snapshot["collection"])
            snapshot_path = Path(str(snapshot["download"]["path"]))
            checksum = str(snapshot["download"]["checksum_actual"])
            if restore_method == "upload":
                restore_payload = _upload_snapshot(isolated_url, collection_name, snapshot_path, checksum)
            else:
                restore_payload = {
                    "status": "ok",
                    "method": "startup",
                    "snapshot_argument": _snapshot_cli_argument(snapshot_path, collection_name, cwd=run_dir),
                }
            restored_count = _collection_count(isolated_client, collection_name)
            source_count = int(snapshot["source_count"])
            count_match = restored_count == source_count
            payload["collections"].append(
                {
                    "source_collection": collection_name,
                    "restored_collection": collection_name,
                    "aliases_to_recreate_after_cutover": alias_by_collection.get(collection_name, []),
                    "source_count": source_count,
                    "restored_count": restored_count,
                    "count_match": count_match,
                    "snapshot": snapshot,
                    "restore": restore_payload,
                }
            )
            if not count_match:
                payload["failures"].append(
                    f"{collection_name}: restored_count={restored_count} did not match source_count={source_count}"
                )

        alias_map_path = run_dir / "alias_collection_map.json"
        alias_map = {
            "created_at": _now_iso(),
            "note": "Qdrant collection snapshots do not include collection aliases; recreate these after a future cutover.",
            "aliases": payload["aliases"],
            "collections": [
                {
                    "source_collection": item["source_collection"],
                    "target_collection": item["restored_collection"],
                    "aliases_to_recreate_after_cutover": item["aliases_to_recreate_after_cutover"],
                    "source_count": item["source_count"],
                    "restored_count": item["restored_count"],
                    "count_match": item["count_match"],
                }
                for item in payload["collections"]
            ],
        }
        alias_map_path.write_text(json.dumps(alias_map, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        payload["artifacts"]["alias_collection_map"] = str(alias_map_path)
        payload["status"] = "ok" if not payload["failures"] else "failed"
    except Exception as exc:
        payload["status"] = "failed"
        payload["failures"].append(str(exc))
    finally:
        if isolated_client is not None:
            isolated_client.close()
        if isolated_process is not None:
            payload["isolated_qdrant_stop"] = _stop_process_tree(isolated_process)
        if not keep_isolated_storage:
            removed: list[str] = []
            for child_name in ("isolated_storage", "isolated_qdrant_snapshots"):
                child_path = run_dir / child_name
                if _safe_remove_tree(child_path, root=run_dir):
                    removed.append(str(child_path))
            payload["isolated_storage_removed"] = removed

        report_path = run_dir / "qdrant_snapshot_migration_drill_report.json"
        payload["artifacts"]["report_json"] = str(report_path)
        report_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        markdown_path = run_dir / "qdrant_snapshot_migration_drill_report.md"
        payload["artifacts"]["report_markdown"] = str(markdown_path)
        markdown_path.write_text(_render_markdown(payload), encoding="utf-8")
        report_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return payload


def _render_markdown(payload: dict[str, Any]) -> str:
    lines = [
        "---",
        "status: " + str(payload.get("status", "unknown")),
        "task: 178.4",
        "created: " + str(payload.get("created_at", "")),
        "---",
        "",
        "# Qdrant snapshot migration drill - Task 178.4",
        "",
        "## Result",
        "",
        f"- Status: `{payload.get('status')}`",
        f"- Source Qdrant: `{payload.get('source_url')}`",
        f"- Isolated Qdrant: `{payload.get('isolated_url')}`",
        f"- Run directory: `{payload.get('run_dir')}`",
        "",
        "## Official Qdrant basis",
        "",
        "- Qdrant collection snapshots capture a collection's data and configuration; aliases are handled separately: https://qdrant.tech/documentation/operations/snapshots/",
        "- Snapshot creation endpoint: https://api.qdrant.tech/api-reference/snapshots/create-snapshot",
        "- Uploaded snapshot restore endpoint: https://api.qdrant.tech/api-reference/snapshots/recover-from-uploaded-snapshot/",
        "",
        "## Live mutation boundary",
        "",
        "- Live collections were not deleted, overwritten, or restored into.",
        "- Live operations were limited to creating snapshots, downloading snapshots, and cleaning temporary remote snapshot files.",
        "- Restore proof targeted only isolated native Qdrant storage on alternate ports.",
        "",
        "## Collection and alias map",
        "",
        "| Source collection | Restored collection | Source points | Restored points | Count match | Aliases to recreate |",
        "| --- | --- | ---: | ---: | --- | --- |",
    ]
    for item in payload.get("collections", []):
        aliases = ", ".join(item.get("aliases_to_recreate_after_cutover", [])) or "(none)"
        lines.append(
            "| {source} | {target} | {source_count} | {restored_count} | {match} | {aliases} |".format(
                source=item.get("source_collection"),
                target=item.get("restored_collection"),
                source_count=item.get("source_count"),
                restored_count=item.get("restored_count"),
                match="yes" if item.get("count_match") else "no",
                aliases=aliases,
            )
        )
    lines.extend(
        [
            "",
            "Alias map JSON:",
            "",
            f"`{payload.get('artifacts', {}).get('alias_collection_map')}`",
            "",
            "## Rollback path",
            "",
            "Because this drill restored only into isolated native Qdrant storage, no live collection rollback is required for this run.",
            "",
            "If a future native cutover fails:",
            "",
            "1. Stop only the supervised native sidecar process.",
            "2. Restore the previous native config or quarantine suspect native storage before retrying.",
            "3. Rerun `C:\\AI_STATION\\scripts\\start_ai_station_session.cmd` or `context_ops.py supervisor-start --service qdrant-shared`.",
            "4. Verify `C:\\AI_STATION\\scripts\\check_ai_station_health.ps1 -Json -FailOnError`.",
            "5. Do not restore into live collections without a fresh explicit task scope and snapshot evidence.",
            "",
            "## Failures / warnings",
            "",
        ]
    )
    failures = payload.get("failures", [])
    warnings = payload.get("warnings", [])
    if not failures and not warnings:
        lines.append("- None.")
    for failure in failures:
        lines.append(f"- Failure: {failure}")
    for warning in warnings:
        lines.append(f"- Warning: {warning}")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    args = build_parser().parse_args()
    collections = args.collections or [str(item) for item in get_backup_settings().get("collections", [])]
    if not collections:
        raise RuntimeError("No Qdrant collections were configured for the drill.")
    payload = run_drill(
        label=args.label,
        source_url=args.source_url,
        collections=collections,
        artifact_root=args.artifact_root,
        native_qdrant=args.native_qdrant.resolve(),
        isolated_http_port=args.isolated_http_port,
        isolated_grpc_port=args.isolated_grpc_port,
        startup_timeout_seconds=args.startup_timeout_seconds,
        restore_method=args.restore_method,
        keep_remote_snapshots=args.keep_remote_snapshots,
        keep_isolated_storage=args.keep_isolated_storage,
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload.get("status") == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
