from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any


AI_STATION_ROOT = Path("C:/AI_STATION")
PROJECT_ROOT = Path(__file__).resolve().parent
CONTEXT_CONFIG_DIR = AI_STATION_ROOT / "hub" / "config" / "context"
CONTEXT_DATA_DIR = AI_STATION_ROOT / "hub" / "data" / "context"
CONTEXT_CACHE_DIR = CONTEXT_DATA_DIR / "cache"
CONTEXT_SERVICE_STATE_DIR = CONTEXT_DATA_DIR / "service"
CONTEXT_BACKUP_DIR = CONTEXT_DATA_DIR / "backups"
CONTEXT_LOG_DIR = CONTEXT_DATA_DIR / "logs"
BOOKMARK_DATA_DIR = AI_STATION_ROOT / "hub" / "data" / "bookmarks"
LEGACY_BOOKMARK_DB = Path(tempfile.gettempdir()) / "ai_station_bookmark_research.db"
LEGACY_BOOKMARK_QDRANT = Path(tempfile.gettempdir()) / "ai_station_bookmark_qdrant"
CANONICAL_BOOKMARK_DB = BOOKMARK_DATA_DIR / "ai_station_bookmark_research.db"
CANONICAL_BOOKMARK_QDRANT = BOOKMARK_DATA_DIR / "qdrant"


@dataclass(frozen=True)
class ContextPaths:
    ai_station_root: Path = AI_STATION_ROOT
    project_root: Path = PROJECT_ROOT
    config_dir: Path = CONTEXT_CONFIG_DIR
    data_dir: Path = CONTEXT_DATA_DIR
    cache_dir: Path = CONTEXT_CACHE_DIR
    service_state_dir: Path = CONTEXT_SERVICE_STATE_DIR
    backup_dir: Path = CONTEXT_BACKUP_DIR
    log_dir: Path = CONTEXT_LOG_DIR
    bookmark_data_dir: Path = BOOKMARK_DATA_DIR
    canonical_bookmark_db: Path = CANONICAL_BOOKMARK_DB
    canonical_bookmark_qdrant: Path = CANONICAL_BOOKMARK_QDRANT
    legacy_bookmark_db: Path = LEGACY_BOOKMARK_DB
    legacy_bookmark_qdrant: Path = LEGACY_BOOKMARK_QDRANT


def ensure_context_dirs() -> ContextPaths:
    paths = ContextPaths()
    paths.data_dir.mkdir(parents=True, exist_ok=True)
    paths.cache_dir.mkdir(parents=True, exist_ok=True)
    paths.service_state_dir.mkdir(parents=True, exist_ok=True)
    paths.backup_dir.mkdir(parents=True, exist_ok=True)
    paths.log_dir.mkdir(parents=True, exist_ok=True)
    paths.bookmark_data_dir.mkdir(parents=True, exist_ok=True)
    paths.canonical_bookmark_qdrant.mkdir(parents=True, exist_ok=True)
    return paths


def load_json_file(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise RuntimeError(f"Expected JSON object in {path}")
    return payload


def load_context_json(filename: str) -> dict[str, Any]:
    return load_json_file(CONTEXT_CONFIG_DIR / filename)


def load_context_documents() -> dict[str, dict[str, Any]]:
    return {
        "services": load_context_json("services.json"),
        "datasets": load_context_json("datasets.json"),
        "authority_policy": load_context_json("authority_policy.json"),
        "routing_policy": load_context_json("routing_policy.json"),
        "profiles": load_context_json("profiles.json"),
        "runtime": load_context_json("runtime.json"),
        "plan_contract": load_context_json("plan_contract.json"),
    }


def resolve_bookmark_db_path() -> Path:
    if CANONICAL_BOOKMARK_DB.exists():
        return CANONICAL_BOOKMARK_DB
    return LEGACY_BOOKMARK_DB


def resolve_bookmark_qdrant_path() -> Path:
    if CANONICAL_BOOKMARK_QDRANT.exists() and any(CANONICAL_BOOKMARK_QDRANT.iterdir()):
        return CANONICAL_BOOKMARK_QDRANT
    return LEGACY_BOOKMARK_QDRANT
