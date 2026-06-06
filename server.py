from __future__ import annotations

import json
import os
from typing import Any

from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from context_service import ContextService
from mem0_adapter import DEFAULT_USER_ID as DEFAULT_MEMORY_USER_ID
from filemind_adapter import warm_runtime as warm_filemind_runtime
from observability import TraceContextMiddleware, current_transport, observe_operation, render_prometheus_metrics


SERVER_NAME = "AI_STATION Context MCP"
MCP_REQUIRED_ACCEPT_TYPES = ("application/json", "text/event-stream")
TRUE_ENV_VALUES = {"1", "true", "yes"}


def _startup_filemind_warmup_enabled() -> bool:
    """Return whether the HTTP server should warm FileMind embeddings at boot.

    Startup warmup loads the local embedding model and can monopolize the
    Windows Python process long enough for health/readiness probes to time out.
    Keep the MCP server responsive by default; explicit diagnostics can opt in.
    """

    return os.environ.get("AI_STATION_CONTEXT_STARTUP_WARM_FILEMIND", "").strip().lower() in TRUE_ENV_VALUES


def _normalize_mcp_accept_header(raw_value: str | None) -> str:
    if not raw_value:
        return ", ".join(MCP_REQUIRED_ACCEPT_TYPES)

    parts = [part.strip() for part in raw_value.split(",") if part.strip()]
    seen = {part.lower() for part in parts}
    for item in MCP_REQUIRED_ACCEPT_TYPES:
        if item not in seen:
            parts.append(item)
    return ", ".join(parts)


class McpCompatibilityMiddleware:
    """Broaden MCP Accept negotiation for stricter clients.

    Some MCP clients are narrower than FastMCP's streamable-HTTP server expects
    during initialization. We normalize the Accept header at the edge so native
    Codex/Claude-style clients can still complete the handshake.
    """

    def __init__(self, app: Any, *, mcp_path: str) -> None:
        self.app = app
        self.mcp_path = mcp_path.rstrip("/") or "/mcp"

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "")
        if path not in {self.mcp_path, f"{self.mcp_path}/"}:
            await self.app(scope, receive, send)
            return

        headers = list(scope.get("headers", []))
        normalized_headers: list[tuple[bytes, bytes]] = []
        accept_found = False
        for key, value in headers:
            if key.lower() == b"accept":
                accept_found = True
                normalized = _normalize_mcp_accept_header(value.decode("latin-1", errors="ignore"))
                normalized_headers.append((key, normalized.encode("latin-1")))
            else:
                normalized_headers.append((key, value))
        if not accept_found:
            normalized_headers.append((b"accept", _normalize_mcp_accept_header(None).encode("latin-1")))

        updated_scope = dict(scope)
        updated_scope["headers"] = normalized_headers
        await self.app(updated_scope, receive, send)


def _tool_transport() -> str:
    return current_transport() or "stdio"


def _attach_trace_payload(trace, payload: dict[str, Any]) -> dict[str, Any]:
    return trace.attach(payload)


def create_mcp() -> FastMCP:
    service = ContextService()
    if _startup_filemind_warmup_enabled():
        warm_filemind_runtime(block=False)
    mcp = FastMCP(SERVER_NAME)

    @mcp.tool("list_datasets")
    def list_datasets() -> dict[str, Any]:
        """List shared semantic datasets, manifests, filters, and live status."""

        payload: dict[str, Any]
        with observe_operation("list_datasets", transport=_tool_transport()) as trace:
            payload = service.list_datasets()
            trace.add_fields(dataset_count=len(payload.get("datasets", [])))
        return _attach_trace_payload(trace, payload)

    @mcp.tool("list_context_lanes")
    def list_context_lanes() -> dict[str, Any]:
        """List first-class context retrieval lanes, including Obsidian/qmd and NotebookLM."""

        payload: dict[str, Any]
        with observe_operation("list_context_lanes", transport=_tool_transport()) as trace:
            payload = service.list_context_lanes()
            trace.add_fields(lane_count=len(payload.get("lanes", [])))
        return _attach_trace_payload(trace, payload)

    @mcp.tool("semantic_search")
    def semantic_search(
        query: str,
        intent: str | None = None,
        dataset_ids_json: str | None = None,
        filters_json: str | None = None,
        limit: int = 5,
        session_mode: str = "interactive",
    ) -> dict[str, Any]:
        """Search FileMind and bookmark semantic datasets through the canonical context layer."""

        dataset_ids = json.loads(dataset_ids_json) if dataset_ids_json else None
        if dataset_ids is not None and not isinstance(dataset_ids, list):
            raise RuntimeError("dataset_ids_json must decode to a JSON array.")
        filters = json.loads(filters_json) if filters_json else None
        if filters is not None and not isinstance(filters, dict):
            raise RuntimeError("filters_json must decode to a JSON object.")
        payload: dict[str, Any]
        with observe_operation("semantic_search", transport=_tool_transport()) as trace:
            payload = service.semantic_search(
                query,
                intent=intent,
                dataset_ids=[str(item) for item in dataset_ids] if dataset_ids else None,
                filters=filters,
                limit=limit,
                session_mode=session_mode,
            )
            trace.add_fields(
                route_kind=payload.get("route", {}).get("route_kind"),
                used_datasets=payload.get("used_datasets", []),
                result_count=len(payload.get("results", [])),
            )
        return _attach_trace_payload(trace, payload)

    @mcp.tool("get_document")
    def get_document(document_id: str) -> dict[str, Any]:
        """Fetch full content for a FileMind or bookmark document returned by semantic_search."""

        payload: dict[str, Any]
        with observe_operation("get_document", transport=_tool_transport()) as trace:
            payload = service.get_document(document_id)
            trace.add_fields(document_id=document_id)
        return _attach_trace_payload(trace, payload)

    @mcp.tool("recall_memory")
    def recall_memory(
        query: str,
        user_id: str = DEFAULT_MEMORY_USER_ID,
        agent_id: str | None = None,
        limit: int = 5,
        session_mode: str = "interactive",
    ) -> dict[str, Any]:
        """Recall durable shared memories through the canonical context gateway without exposing writes."""

        payload: dict[str, Any]
        with observe_operation("recall_memory", transport=_tool_transport()) as trace:
            payload = service.recall_memory(
                query,
                user_id=user_id,
                agent_id=agent_id,
                limit=limit,
                session_mode=session_mode,
            )
            trace.add_fields(result_count=len(payload.get("results", [])), user_id=user_id, agent_id=agent_id)
        return _attach_trace_payload(trace, payload)

    @mcp.tool("get_context_package")
    def get_context_package(
        agent_id: str = "unknown",
        session_mode: str = "interactive",
        profile: str = "base",
        include_full_task: bool = False,
        max_task_text_chars: int = 700,
    ) -> dict[str, Any]:
        """Return the versioned startup context package for an agent session.

        Task bodies are compact by default; use `include_full_task=true` only
        for explicit debugging when the caller accepts the larger payload.
        """

        payload: dict[str, Any]
        with observe_operation("get_context_package", transport=_tool_transport()) as trace:
            payload = service.build_context_package(
                agent_id=agent_id,
                session_mode=session_mode,
                profile=profile,
                include_full_task=include_full_task,
                max_task_text_chars=max_task_text_chars,
            )
            trace.add_fields(
                agent_id=agent_id,
                session_mode=session_mode,
                profile=profile,
                include_full_task=include_full_task,
            )
        return _attach_trace_payload(trace, payload)

    @mcp.tool("get_next_task_brief")
    def get_next_task_brief(
        task_id: int | None = None,
        task_tag: str = "master",
        max_text_chars: int = 700,
        include_policy: bool = True,
    ) -> dict[str, Any]:
        """Return a compact Task Master next-task brief without full startup context."""

        payload: dict[str, Any]
        with observe_operation("get_next_task_brief", transport=_tool_transport()) as trace:
            payload = service.build_next_task_brief(
                task_id=task_id,
                task_tag=task_tag,
                max_text_chars=max_text_chars,
                include_policy=include_policy,
            )
            task = payload.get("task") if isinstance(payload.get("task"), dict) else {}
            trace.add_fields(
                task_id=task_id,
                task_tag=task_tag,
                selected_task_id=task.get("id"),
                estimated_tokens=payload.get("budget", {}).get("estimated_tokens"),
            )
        return _attach_trace_payload(trace, payload)

    @mcp.tool("get_task_packet")
    def get_task_packet(
        task_ref: str | None = None,
        task_tag: str = "master",
        include_git: bool = True,
        max_text_chars: int = 900,
    ) -> dict[str, Any]:
        """Return an exact compact Task Master packet for a task/subtask id."""

        payload: dict[str, Any]
        with observe_operation("get_task_packet", transport=_tool_transport()) as trace:
            payload = service.build_task_packet(
                task_ref=task_ref,
                task_tag=task_tag,
                include_git=include_git,
                max_text_chars=max_text_chars,
            )
            trace.add_fields(
                task_ref=task_ref,
                task_tag=task_tag,
                include_git=include_git,
                packet_task_id=payload.get("task_id"),
                packet_tokens=payload.get("measurements", {}).get("packet_approx_tokens"),
            )
        return _attach_trace_payload(trace, payload)

    @mcp.tool("get_readiness")
    def get_readiness() -> dict[str, Any]:
        """Return live readiness for the canonical context layer and its downstream authorities."""

        payload: dict[str, Any]
        with observe_operation("get_readiness", transport=_tool_transport()) as trace:
            payload = service.get_readiness(force_refresh=True)
            trace.add_fields(result_status=payload.get("status"))
        return _attach_trace_payload(trace, payload)

    @mcp.tool("explain_routing")
    def explain_routing(
        query: str,
        intent: str | None = None,
        session_mode: str = "interactive",
    ) -> dict[str, Any]:
        """Explain whether a query should route to Mem0, FileMind, bookmarks, or multiple datasets."""

        payload: dict[str, Any]
        with observe_operation("explain_routing", transport=_tool_transport()) as trace:
            payload = service.explain_routing(query, intent=intent, session_mode=session_mode)
            trace.add_fields(route_kind=payload.get("route_kind"), datasets=payload.get("datasets", []))
        return _attach_trace_payload(trace, payload)

    @mcp.resource("context://datasets/manifest", mime_type="application/json")
    def datasets_manifest_resource() -> str:
        return json.dumps(service.list_datasets(), ensure_ascii=False, indent=2)

    @mcp.resource("context://lanes/manifest", mime_type="application/json")
    def context_lanes_manifest_resource() -> str:
        return json.dumps(service.list_context_lanes(), ensure_ascii=False, indent=2)

    @mcp.resource("context://policy/authority", mime_type="application/json")
    def authority_resource() -> str:
        return json.dumps(service.documents["authority_policy"], ensure_ascii=False, indent=2)

    @mcp.resource("context://policy/routing", mime_type="application/json")
    def routing_resource() -> str:
        return json.dumps(service.documents["routing_policy"], ensure_ascii=False, indent=2)

    @mcp.resource("context://health/readiness", mime_type="application/json")
    def readiness_resource() -> str:
        return json.dumps(service.get_readiness(force_refresh=True), ensure_ascii=False, indent=2)

    @mcp.resource("context://services/snapshot", mime_type="application/json")
    def services_resource() -> str:
        return json.dumps(service.get_readiness()["service_snapshot"], ensure_ascii=False, indent=2)

    @mcp.custom_route("/health", methods=["GET"], include_in_schema=False)
    async def health_route(_: Request) -> JSONResponse:
        payload: dict[str, Any]
        with observe_operation("health", transport="http") as trace:
            payload = service.get_health_summary()
            trace.add_fields(result_status=payload.get("status"))
        return JSONResponse(_attach_trace_payload(trace, payload), status_code=200)

    @mcp.custom_route("/ready", methods=["GET"], include_in_schema=False)
    async def ready_route(_: Request) -> JSONResponse:
        with observe_operation("ready", transport="http") as trace:
            payload = service.get_ready_summary()
            trace.add_fields(result_status=payload.get("status"))
        status_code = 200 if payload.get("status") == "ok" else 503
        return JSONResponse(_attach_trace_payload(trace, payload), status_code=status_code)

    @mcp.custom_route("/", methods=["GET"], include_in_schema=False)
    async def root_route(_: Request) -> JSONResponse:
        with observe_operation("root", transport="http") as trace:
            payload = service.get_health_summary()
            payload["mcp_path"] = "/mcp"
            payload["ready_path"] = "/ready"
            trace.add_fields(result_status=payload.get("status"))
        return JSONResponse(_attach_trace_payload(trace, payload), status_code=200)

    @mcp.custom_route("/metrics", methods=["GET"], include_in_schema=False)
    async def metrics_route(_: Request) -> PlainTextResponse:
        with observe_operation("metrics", transport="http"):
            payload = render_prometheus_metrics()
        return PlainTextResponse(payload, status_code=200, media_type="text/plain; version=0.0.4")

    return mcp


def create_http_app(*, path: str = "/mcp", stateless_http: bool = True):
    mcp = create_mcp()
    app = mcp.http_app(path=path, stateless_http=stateless_http, transport="http")
    app = McpCompatibilityMiddleware(app, mcp_path=path)
    return TraceContextMiddleware(app)
