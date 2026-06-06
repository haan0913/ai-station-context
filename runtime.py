from __future__ import annotations

import json
import os
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Iterable

from context_config import load_context_json


REQUIRED_CONTEXT_MODULES = ("fastmcp", "qdrant_client", "requests", "uvicorn")


def _python_metadata(python_exe: Path, modules: Iterable[str]) -> dict[str, object]:
    if not python_exe.exists():
        return {
            "exists": False,
            "path": str(python_exe),
            "version": None,
            "major_minor": None,
            "modules": {module: False for module in modules},
            "has_required_modules": False,
        }

    script = """
import importlib.util
import json
import sys

mods = %s
payload = {
    "version": ".".join(str(part) for part in sys.version_info[:3]),
    "major_minor": f"{sys.version_info[0]}.{sys.version_info[1]}",
    "modules": {mod: importlib.util.find_spec(mod) is not None for mod in mods},
}
payload["has_required_modules"] = all(payload["modules"].values())
print(json.dumps(payload, ensure_ascii=False))
""" % (
        repr(tuple(modules)),
    )
    completed = subprocess.run(
        [str(python_exe), "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        return {
            "exists": True,
            "path": str(python_exe),
            "version": None,
            "major_minor": None,
            "modules": {module: False for module in modules},
            "has_required_modules": False,
            "error": (completed.stderr or completed.stdout or "").strip() or f"python exited with {completed.returncode}",
        }

    try:
        payload = json.loads(completed.stdout.strip() or "{}")
    except json.JSONDecodeError as exc:
        payload = {
            "version": None,
            "major_minor": None,
            "modules": {module: False for module in modules},
            "has_required_modules": False,
            "error": f"invalid python metadata response: {exc}",
        }

    payload["exists"] = True
    payload["path"] = str(python_exe)
    return payload


def _python_has_modules(python_exe: Path, modules: Iterable[str]) -> bool:
    return bool(_python_metadata(python_exe, modules).get("has_required_modules"))


def _detect_uv(selected_python: str | None) -> dict[str, object]:
    uv_on_path = shutil.which("uv")
    if uv_on_path:
        return {
            "available": True,
            "source": "path",
            "command": [uv_on_path],
        }

    if selected_python:
        completed = subprocess.run(
            [selected_python, "-m", "uv", "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode == 0:
            return {
                "available": True,
                "source": "python-module",
                "command": [selected_python, "-m", "uv"],
            }

    return {
        "available": False,
        "source": None,
        "command": [],
    }


@lru_cache(maxsize=1)
def get_runtime_status() -> dict[str, object]:
    runtime = load_context_json("runtime.json")
    semantic_core = runtime.get("semantic_core", {})
    project_python_version = str(runtime.get("project_python_version", "3.12"))
    lockfiles = runtime.get("lockfiles", {})
    venv_python = Path(semantic_core.get("venv_path", "")) / "Scripts" / "python.exe"
    candidates = [
        ("semantic-core-venv", venv_python),
        ("preferred_python", Path(semantic_core.get("preferred_python", ""))),
        ("fallback_python", Path(semantic_core.get("fallback_python", ""))),
    ]

    inspected_candidates: list[dict[str, object]] = []
    selected_candidate: dict[str, object] | None = None
    for label, candidate in candidates:
        metadata = _python_metadata(candidate, REQUIRED_CONTEXT_MODULES)
        metadata["label"] = label
        metadata["preferred"] = label == "semantic-core-venv"
        inspected_candidates.append(metadata)
        if selected_candidate is None and metadata.get("exists") and metadata.get("has_required_modules"):
            selected_candidate = metadata

    dedicated_runtime_ready = any(
        item.get("label") == "semantic-core-venv" and item.get("has_required_modules") for item in inspected_candidates
    )
    selected_source = selected_candidate.get("label") if selected_candidate else None
    selected_python = selected_candidate.get("path") if selected_candidate else None
    selected_major_minor = selected_candidate.get("major_minor") if selected_candidate else None
    selected_matches_preferred = bool(selected_major_minor == project_python_version) if selected_major_minor else False
    uv_status = _detect_uv(selected_python)

    return {
        "runtime_manager": runtime.get("runtime_manager", "unknown"),
        "project_python_version": project_python_version,
        "required_modules": list(REQUIRED_CONTEXT_MODULES),
        "candidates": inspected_candidates,
        "selected_source": selected_source,
        "selected_python": selected_python,
        "selected_major_minor": selected_major_minor,
        "selected_matches_preferred_version": selected_matches_preferred,
        "dedicated_runtime_ready": dedicated_runtime_ready,
        "using_fallback_python": selected_source == "fallback_python",
        "uv_available": bool(uv_status.get("available")),
        "uv_source": uv_status.get("source"),
        "uv_command": list(uv_status.get("command", [])),
        "bootstrap_script": runtime.get("bootstrap_script"),
        "lockfiles": {
            "requirements_lock": str(lockfiles.get("requirements_lock", "")),
            "uv_lock": str(lockfiles.get("uv_lock", "")),
            "uv_lock_exists": Path(str(lockfiles.get("uv_lock", ""))).exists() if lockfiles.get("uv_lock") else False,
            "requirements_lock_exists": Path(str(lockfiles.get("requirements_lock", ""))).exists()
            if lockfiles.get("requirements_lock")
            else False,
        },
    }


def resolve_context_python() -> Path:
    status = get_runtime_status()
    selected_python = status.get("selected_python")
    if selected_python:
        return Path(str(selected_python))
    raise RuntimeError("No Python runtime with FastMCP + qdrant-client available for ai-station-context.")


def get_shared_service_environment() -> dict[str, str]:
    runtime = load_context_json("runtime.json")
    payload = {str(key): str(value) for key, value in runtime.get("shared_service_env", {}).items()}

    cache_probes = [Path(item) for item in runtime.get("huggingface_cache_probes", [])]
    if cache_probes and not any(path.exists() for path in cache_probes):
        return payload

    payload.update({str(key): str(value) for key, value in runtime.get("offline_env", {}).items()})
    return payload


def apply_offline_env() -> dict[str, str]:
    applied: dict[str, str] = {}
    shared_env = get_shared_service_environment()
    runtime = load_context_json("runtime.json")

    for key, value in runtime.get("shared_service_env", {}).items():
        if os.environ.get(key) is None:
            os.environ[key] = str(value)
            applied[key] = str(value)

    cache_probes = [Path(item) for item in runtime.get("huggingface_cache_probes", [])]
    if cache_probes and not any(path.exists() for path in cache_probes):
        return applied

    for key, value in shared_env.items():
        if os.environ.get(key) is None and key in runtime.get("offline_env", {}):
            os.environ[key] = str(value)
            applied[key] = str(value)
    return applied
