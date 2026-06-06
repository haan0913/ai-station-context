from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import sys
import threading
import time
from pathlib import Path
from collections.abc import Callable
from typing import Any

import requests


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from context_service import ContextService  # noqa: E402
from filemind_adapter import warm_runtime as warm_filemind_runtime  # noqa: E402
from operations import (  # noqa: E402
    get_context_http_settings,
    get_smoke_settings,
    validate_operator_mode_contract,
)


DEFAULT_FUTURE_TIMEOUT_SECONDS = 180
DEFAULT_SUITE_TIMEOUT_SECONDS = 300


class SmokeTimeoutError(TimeoutError):
    """Raised when a bounded smoke phase exceeds its internal timeout."""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run an end-to-end smoke suite against ai-station-context."
    )
    parser.add_argument("--workers", type=int)
    parser.add_argument("--iterations", type=int)
    parser.add_argument(
        "--search-repetitions",
        type=int,
        help="Number of workspace+research dataset search pairs to run; defaults to one bounded pair.",
    )
    parser.add_argument(
        "--future-timeout-seconds",
        type=int,
        default=DEFAULT_FUTURE_TIMEOUT_SECONDS,
        help="Maximum seconds to wait for each parallel smoke phase before cancelling unfinished futures.",
    )
    parser.add_argument(
        "--suite-timeout-seconds",
        type=int,
        default=DEFAULT_SUITE_TIMEOUT_SECONDS,
        help="Hard wall-clock guard for the whole smoke process; exits with code 124 if exceeded.",
    )
    return parser


def _install_suite_watchdog(timeout_seconds: int | None) -> threading.Timer | None:
    if timeout_seconds is None or timeout_seconds <= 0:
        return None

    def _timeout() -> None:
        payload = {
            "status": "failed",
            "failures": [
                f"context_smoke.py exceeded suite timeout of {timeout_seconds}s."
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
        os._exit(124)

    timer = threading.Timer(timeout_seconds, _timeout)
    timer.daemon = True
    timer.start()
    return timer


def _run_parallel(
    label: str,
    jobs: list[Callable[[], dict[str, Any]]],
    *,
    workers: int,
    timeout_seconds: float,
) -> list[dict[str, Any]]:
    if not jobs:
        return []

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers))
    futures: dict[concurrent.futures.Future[dict[str, Any]], int] = {}
    results: list[dict[str, Any] | None] = [None] * len(jobs)
    try:
        futures = {executor.submit(job): index for index, job in enumerate(jobs)}
        for future in concurrent.futures.as_completed(
            futures, timeout=max(0.001, float(timeout_seconds))
        ):
            results[futures[future]] = future.result()
    except concurrent.futures.TimeoutError as exc:
        for future in futures:
            future.cancel()
        unfinished = sum(1 for future in futures if not future.done())
        raise SmokeTimeoutError(
            f"{label} timed out after {timeout_seconds}s with {unfinished} unfinished future(s)."
        ) from exc
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    return [item for item in results if item is not None]


def _http_probe(url: str) -> dict[str, Any]:
    started = time.perf_counter()
    response = requests.get(url, timeout=10)
    return {
        "url": url,
        "status_code": response.status_code,
        "ok": response.status_code == 200,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
    }


def _build_package(agent_id: str) -> dict[str, Any]:
    service = ContextService()
    package = service.build_context_package(
        agent_id=agent_id, session_mode="interactive", profile="base"
    )
    return {
        "agent_id": agent_id,
        "manifest_version": package.get("manifest_version"),
        "policy_version": package.get("policy_version"),
        "service_snapshot_version": package.get("service_snapshot_version"),
        "active_mcp_servers": package.get("active_mcp_servers", []),
        "plan_status": package.get("plan_alignment", {}).get("status"),
    }


def _semantic_search(query: str, intent: str | None = None) -> dict[str, Any]:
    service = ContextService()
    started = time.perf_counter()
    payload = service.semantic_search(query, intent=intent, limit=3)
    return {
        "query": query,
        "intent": intent,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
        "status": payload.get("status"),
        "route": payload.get("route", {}),
        "result_count": len(payload.get("results", [])),
        "used_datasets": payload.get("used_datasets", []),
        "warnings": payload.get("warnings", []),
    }


def _recall_memory(query: str) -> dict[str, Any]:
    service = ContextService()
    started = time.perf_counter()
    payload = service.recall_memory(query, limit=3)
    return {
        "query": query,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
        "status": payload.get("status"),
        "result_count": len(payload.get("results", [])),
        "used_datasets": payload.get("used_datasets", []),
        "warnings": payload.get("warnings", []),
    }


def _package_consistency(packages: list[dict[str, Any]]) -> dict[str, Any]:
    baseline = packages[0]
    mismatches: list[dict[str, Any]] = []
    for item in packages[1:]:
        for key in (
            "manifest_version",
            "policy_version",
            "service_snapshot_version",
            "active_mcp_servers",
            "plan_status",
        ):
            if item.get(key) != baseline.get(key):
                mismatches.append(
                    {
                        "agent_id": item.get("agent_id"),
                        "field": key,
                        "expected": baseline.get(key),
                        "actual": item.get(key),
                    }
                )
    return {
        "status": "ok" if not mismatches else "failed",
        "baseline": baseline,
        "mismatches": mismatches,
    }


def run_smoke_suite(
    *,
    workers: int | None = None,
    iterations: int | None = None,
    search_repetitions: int | None = None,
    future_timeout_seconds: int | None = None,
) -> dict[str, Any]:
    settings = get_smoke_settings()
    http = get_context_http_settings()
    workers = int(workers or settings.get("concurrency_workers", 5))
    iterations = int(iterations or settings.get("http_probe_iterations", 5))
    search_repetitions = int(
        search_repetitions or settings.get("search_repetitions", 1)
    )
    future_timeout_seconds = int(
        future_timeout_seconds
        or settings.get("future_timeout_seconds", DEFAULT_FUTURE_TIMEOUT_SECONDS)
    )
    agent_ids = list(settings.get("agent_ids", ["codex"]))
    memory_query = str(
        settings.get("memory_query", "What did we decide about the semantic layer?")
    )
    workspace_query = str(
        settings.get("workspace_query", "ai station context runtime qdrant")
    )
    research_query = str(
        settings.get("research_query", "bookmark research summary thread")
    )

    prewarm = warm_filemind_runtime(block=True)
    started = time.perf_counter()
    health_probe = _http_probe(http["health_url"])
    ready_probe = _http_probe(http["ready_url"])

    packages = _run_parallel(
        "context package build",
        [lambda agent_id=agent_id: _build_package(agent_id) for agent_id in agent_ids],
        workers=workers,
        timeout_seconds=future_timeout_seconds,
    )

    package_consistency = _package_consistency(packages)

    service = ContextService()
    readiness = service.get_readiness()
    operator_mode_contract = validate_operator_mode_contract(
        readiness.get("operations", {}).get("status", {})
    )
    memory_recall = _recall_memory(memory_query)
    routing = {
        "memory": service.explain_routing(memory_query),
        "workspace": service.explain_routing(workspace_query, intent="workspace"),
        "research": service.explain_routing(research_query, intent="research"),
    }

    search_jobs = [
        (workspace_query, "workspace"),
        (research_query, "research"),
    ] * max(1, search_repetitions)
    searches = _run_parallel(
        "dataset concurrency search",
        [
            lambda query=query, intent=intent: _semantic_search(query, intent)
            for query, intent in search_jobs
        ],
        workers=workers,
        timeout_seconds=future_timeout_seconds,
    )

    http_jobs: list[Callable[[], dict[str, Any]]] = []
    for _ in range(max(1, iterations)):
        http_jobs.append(lambda url=http["health_url"]: _http_probe(url))
        http_jobs.append(lambda url=http["ready_url"]: _http_probe(url))
    http_results = _run_parallel(
        "concurrent HTTP probes",
        http_jobs,
        workers=workers,
        timeout_seconds=future_timeout_seconds,
    )

    failures: list[str] = []
    if not health_probe["ok"]:
        failures.append("Health endpoint probe failed.")
    if not ready_probe["ok"]:
        failures.append("Ready endpoint probe failed.")
    if readiness.get("status") != "ok":
        failures.append(f"Live readiness reported {readiness.get('status')}.")
    if prewarm.get("status") != "ready":
        failures.append("FileMind warmup did not reach ready state.")
    if package_consistency["status"] != "ok":
        failures.append(
            "Context package versions or active MCP servers drifted across agents."
        )
    failures.extend(operator_mode_contract.get("problems", []))
    if routing["memory"].get("route_kind") != "memory":
        failures.append("Memory query did not route to mem0-memory.")
    if "filemind-main" not in routing["workspace"].get("datasets", []):
        failures.append("Workspace query did not route to filemind-main.")
    if "bookmark-library" not in routing["research"].get("datasets", []):
        failures.append("Research query did not route to bookmark-library.")
    if any(not item.get("ok") for item in http_results):
        failures.append("Concurrent HTTP probes observed a non-200 response.")
    if any(item.get("route", {}).get("route_kind") == "memory" for item in searches):
        failures.append("Dataset concurrency search unexpectedly routed to memory.")
    if memory_recall.get("status") != "ok" or memory_recall.get("warnings"):
        failures.append("Memory recall smoke returned degraded status or warnings.")
    if any(item.get("status") != "ok" or item.get("warnings") for item in searches):
        failures.append(
            "Concurrent dataset searches returned degraded status or warnings."
        )

    return {
        "status": "ok" if not failures else "failed",
        "prewarm": prewarm,
        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
        "health_probe": health_probe,
        "ready_probe": ready_probe,
        "packages": packages,
        "package_consistency": package_consistency,
        "readiness": readiness,
        "operator_mode_contract": operator_mode_contract,
        "memory_recall": memory_recall,
        "routing": routing,
        "searches": searches,
        "http_results": http_results,
        "failures": failures,
    }


def main() -> int:
    args = build_parser().parse_args()
    watchdog = _install_suite_watchdog(args.suite_timeout_seconds)
    try:
        try:
            result = run_smoke_suite(
                workers=args.workers,
                iterations=args.iterations,
                search_repetitions=args.search_repetitions,
                future_timeout_seconds=args.future_timeout_seconds,
            )
        except SmokeTimeoutError as exc:
            result = {"status": "failed", "failures": [str(exc)]}
            print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
            os._exit(124)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("status") == "ok" else 1
    finally:
        if watchdog is not None:
            watchdog.cancel()


if __name__ == "__main__":
    raise SystemExit(main())
