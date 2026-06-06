from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from pathlib import Path


def configure_windows_asyncio_policy() -> None:
    """Use the selector event loop on Windows for stable localhost MCP HTTP.

    The default Windows proactor loop can surface transient IOCP accept errors
    (for example WinError 64 when a local MCP client disconnects during
    probing). In this always-local HTTP server, the selector policy is the
    safer compatibility path and keeps health/readiness probes stable.
    """

    if os.name != "nt":
        return
    try:
        import asyncio

        policy_factory = getattr(asyncio, "WindowsSelectorEventLoopPolicy", None)
        if policy_factory is not None:
            asyncio.set_event_loop_policy(policy_factory())
    except Exception:
        # Startup should not fail if the runtime lacks this policy.
        return


configure_windows_asyncio_policy()

import uvicorn  # noqa: E402


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def bootstrap_windows_runtime() -> None:
    if os.name != "nt":
        return

    site_packages = Path(sys.prefix) / "Lib" / "site-packages"
    extra_paths = [
        site_packages / "pywin32_system32",
        site_packages / "win32",
        site_packages / "win32" / "lib",
    ]
    existing = [str(path) for path in extra_paths if path.exists()]
    for path in reversed(existing):
        if path not in sys.path:
            sys.path.insert(0, path)
    if existing:
        os.environ["PATH"] = os.pathsep.join(existing + [os.environ.get("PATH", "")])
        add_dll_directory = getattr(os, "add_dll_directory", None)
        if add_dll_directory is not None:
            for path in existing:
                try:
                    add_dll_directory(path)
                except OSError:
                    continue

bootstrap_windows_runtime()

from server import create_http_app, create_mcp  # noqa: E402
from station_supervisor import StationSupervisor  # noqa: E402


_DEPENDENCY_WATCH_DISABLE_VALUES = {"1", "true", "yes"}
_DEPENDENCY_WATCH_ENABLE_VALUES = {"1", "true", "yes"}


def dependency_watch_enabled() -> bool:
    """Return whether the in-process dependency watch should run.

    The station supervisor already owns dependency recovery. Keeping a second
    watchdog thread inside the MCP HTTP process made the local server unstable
    under repeated Codex/Claude health and MCP probes. Leave this off by
    default; it can still be enabled explicitly for diagnostics.
    """

    if os.environ.get("AI_STATION_DISABLE_DEPENDENCY_WATCH", "").strip().lower() in _DEPENDENCY_WATCH_DISABLE_VALUES:
        return False
    return os.environ.get("AI_STATION_ENABLE_DEPENDENCY_WATCH", "").strip().lower() in _DEPENDENCY_WATCH_ENABLE_VALUES


DEPENDENCY_WATCH_ENABLED = dependency_watch_enabled()
DEPENDENCY_WATCH_POLL_SECONDS = max(5, int(os.environ.get("AI_STATION_DEPENDENCY_WATCH_POLL_SECONDS", "20")))
DEPENDENCY_SERVICE_IDS = ("qdrant-shared", "mem0-memory", "filemind-api")


def _ensure_context_dependencies(*, reason: str) -> None:
    supervisor = StationSupervisor()
    failures: list[str] = []
    for service_id in DEPENDENCY_SERVICE_IDS:
        try:
            supervisor.ensure_service_started(service_id, include_dependencies=True, reason=reason)
        except Exception as exc:  # pragma: no cover - background guardrail
            failures.append(f"{service_id}: {exc}")
    if failures:
        raise RuntimeError("; ".join(failures))


def _guarded_dependency_bootstrap(*, reason: str) -> None:
    try:
        _ensure_context_dependencies(reason=reason)
    except Exception as exc:  # pragma: no cover - background guardrail
        print(f"[ai-station-context] dependency bootstrap failed ({reason}): {exc}", file=sys.stderr, flush=True)


def _start_dependency_watch(*, stop_event: threading.Event | None = None) -> None:
    if not DEPENDENCY_WATCH_ENABLED:
        return

    def _watch() -> None:
        _guarded_dependency_bootstrap(reason="ai-station-context-http-startup")
        while True:
            if stop_event is not None and stop_event.wait(DEPENDENCY_WATCH_POLL_SECONDS):
                return
            if stop_event is None:
                time.sleep(DEPENDENCY_WATCH_POLL_SECONDS)
            _guarded_dependency_bootstrap(reason="ai-station-context-http-watch")

    threading.Thread(target=_watch, daemon=True, name="ai-station-context-dependency-watch").start()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AI_STATION canonical context MCP server.")
    parser.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8070)
    parser.add_argument("--mcp-path", default="/mcp")
    parser.add_argument("--log-level", default="info", choices=("critical", "error", "warning", "info", "debug"))
    parser.add_argument("--stateful-http", action="store_true")
    return parser


def build_http_server(
    *,
    host: str,
    port: int,
    mcp_path: str,
    log_level: str,
    stateless_http: bool = True,
) -> uvicorn.Server:
    app = create_http_app(path=mcp_path, stateless_http=stateless_http)
    config = uvicorn.Config(app, host=host, port=port, log_level=log_level)
    return uvicorn.Server(config)


def serve_http(
    *,
    host: str,
    port: int,
    mcp_path: str,
    log_level: str,
    stateless_http: bool = True,
    stop_event: threading.Event | None = None,
) -> int:
    _start_dependency_watch(stop_event=stop_event)
    server = build_http_server(
        host=host,
        port=port,
        mcp_path=mcp_path,
        log_level=log_level,
        stateless_http=stateless_http,
    )
    if stop_event is not None:
        server.install_signal_handlers = lambda: None

        def _watch_for_shutdown() -> None:
            stop_event.wait()
            server.should_exit = True

        threading.Thread(target=_watch_for_shutdown, daemon=True).start()

    server.run()
    return 0


def main() -> int:
    args = build_parser().parse_args()
    if args.transport == "http":
        return serve_http(
            host=args.host,
            port=args.port,
            mcp_path=args.mcp_path,
            log_level=args.log_level,
            stateless_http=not args.stateful_http,
        )
    else:
        mcp = create_mcp()
        mcp.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
