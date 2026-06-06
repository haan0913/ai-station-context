from __future__ import annotations

import contextvars
import json
import threading
import time
import uuid
from collections import defaultdict
from typing import Any, Mapping

from context_config import ensure_context_dirs
from token_usage import measure_payload_usage


_TRACE_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar("ai_station_context_trace_id", default=None)
_TRANSPORT: contextvars.ContextVar[str | None] = contextvars.ContextVar("ai_station_context_transport", default=None)

_EVENT_LOCK = threading.Lock()
_METRICS_LOCK = threading.Lock()
_METRICS: dict[str, Any] = {
    "started_at": time.time(),
    "requests_total": 0,
    "request_counts": defaultdict(int),
    "latency_sum_ms": defaultdict(float),
    "latency_count": defaultdict(int),
    "last_seen_at": defaultdict(float),
}


def _event_log_path():
    return ensure_context_dirs().log_dir / "ai_station_context_events.jsonl"


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    return str(value)


def _write_event(payload: Mapping[str, Any]) -> None:
    path = _event_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(_json_safe(payload), ensure_ascii=False)
    with _EVENT_LOCK:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")


def generate_trace_id() -> str:
    return uuid.uuid4().hex


def current_trace_id() -> str | None:
    return _TRACE_ID.get()


def current_transport() -> str | None:
    return _TRANSPORT.get()


def bind_trace(*, trace_id: str | None = None, transport: str | None = None) -> "_TraceBinding":
    return _TraceBinding(trace_id=trace_id, transport=transport)


class _TraceBinding:
    def __init__(self, *, trace_id: str | None = None, transport: str | None = None) -> None:
        self.trace_id = trace_id or generate_trace_id()
        self.transport = transport
        self._trace_token: contextvars.Token[str | None] | None = None
        self._transport_token: contextvars.Token[str | None] | None = None

    def __enter__(self) -> str:
        self._trace_token = _TRACE_ID.set(self.trace_id)
        if self.transport is not None:
            self._transport_token = _TRANSPORT.set(self.transport)
        return self.trace_id

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._transport_token is not None:
            _TRANSPORT.reset(self._transport_token)
        if self._trace_token is not None:
            _TRACE_ID.reset(self._trace_token)


class OperationTrace:
    def __init__(self, operation: str, *, transport: str | None = None, trace_id: str | None = None) -> None:
        self.operation = operation
        self.transport = transport or current_transport() or "stdio"
        self.trace_id = trace_id or current_trace_id() or generate_trace_id()
        self.started_at = time.perf_counter()
        self.started_unix = time.time()
        self.latency_ms: float | None = None
        self.status = "ok"
        self.attributes: dict[str, Any] = {}
        self.error: str | None = None
        self._binding: _TraceBinding | None = None

    def __enter__(self) -> "OperationTrace":
        self._binding = bind_trace(trace_id=self.trace_id, transport=self.transport)
        self._binding.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc is not None:
            self.status = "error"
            self.error = str(exc)
        self.latency_ms = round((time.perf_counter() - self.started_at) * 1000, 2)
        _record_metric(
            operation=self.operation,
            transport=self.transport,
            status=self.status,
            latency_ms=self.latency_ms,
        )
        event_payload = {
            "timestamp": round(self.started_unix, 3),
            "event": "operation",
            "operation": self.operation,
            "transport": self.transport,
            "trace_id": self.trace_id,
            "status": self.status,
            "latency_ms": self.latency_ms,
            **self.attributes,
        }
        if self.error:
            event_payload["error"] = self.error
        _write_event(event_payload)
        if self._binding is not None:
            self._binding.__exit__(exc_type, exc, tb)

    def add_fields(self, **fields: Any) -> None:
        for key, value in fields.items():
            if value is not None:
                self.attributes[key] = value

    def attach(self, payload: dict[str, Any]) -> dict[str, Any]:
        trace_payload = dict(payload.get("trace") or {})
        trace_payload.setdefault("trace_id", self.trace_id)
        trace_payload.setdefault("operation", self.operation)
        trace_payload.setdefault("transport", self.transport)
        trace_payload.setdefault("latency_ms", self.latency_ms)
        usage = measure_payload_usage(payload)
        trace_payload.setdefault("usage", usage)
        result = dict(payload)
        result["trace"] = trace_payload
        _write_event(
            {
                "timestamp": round(time.time(), 3),
                "event": "operation_usage",
                "operation": self.operation,
                "transport": self.transport,
                "trace_id": self.trace_id,
                **{f"usage_{key}": value for key, value in usage.items()},
            }
        )
        return result


def observe_operation(operation: str, *, transport: str | None = None, trace_id: str | None = None) -> OperationTrace:
    return OperationTrace(operation, transport=transport, trace_id=trace_id)


def record_event(event: str, **fields: Any) -> None:
    payload = {
        "timestamp": round(time.time(), 3),
        "event": event,
        "trace_id": fields.pop("trace_id", None) or current_trace_id(),
        "transport": fields.pop("transport", None) or current_transport(),
        **fields,
    }
    _write_event(payload)


def _record_metric(*, operation: str, transport: str, status: str, latency_ms: float) -> None:
    request_key = (operation, transport, status)
    latency_key = (operation, transport)
    with _METRICS_LOCK:
        _METRICS["requests_total"] += 1
        _METRICS["request_counts"][request_key] += 1
        _METRICS["latency_sum_ms"][latency_key] += float(latency_ms)
        _METRICS["latency_count"][latency_key] += 1
        _METRICS["last_seen_at"][latency_key] = time.time()


def get_metrics_snapshot() -> dict[str, Any]:
    with _METRICS_LOCK:
        return {
            "started_at": _METRICS["started_at"],
            "requests_total": _METRICS["requests_total"],
            "request_counts": dict(_METRICS["request_counts"]),
            "latency_sum_ms": dict(_METRICS["latency_sum_ms"]),
            "latency_count": dict(_METRICS["latency_count"]),
            "last_seen_at": dict(_METRICS["last_seen_at"]),
        }


def render_prometheus_metrics() -> str:
    snapshot = get_metrics_snapshot()
    lines = [
        "# HELP ai_station_context_requests_total Total observed gateway operations.",
        "# TYPE ai_station_context_requests_total counter",
    ]
    for (operation, transport, status), count in sorted(snapshot["request_counts"].items()):
        lines.append(
            f'ai_station_context_requests_total{{operation="{operation}",transport="{transport}",status="{status}"}} {count}'
        )

    lines.extend(
        [
            "# HELP ai_station_context_request_latency_ms_sum Total observed latency in milliseconds by operation.",
            "# TYPE ai_station_context_request_latency_ms_sum counter",
        ]
    )
    for (operation, transport), value in sorted(snapshot["latency_sum_ms"].items()):
        lines.append(
            f'ai_station_context_request_latency_ms_sum{{operation="{operation}",transport="{transport}"}} {value:.2f}'
        )

    lines.extend(
        [
            "# HELP ai_station_context_request_latency_ms_count Number of observed latencies by operation.",
            "# TYPE ai_station_context_request_latency_ms_count counter",
        ]
    )
    for (operation, transport), count in sorted(snapshot["latency_count"].items()):
        lines.append(
            f'ai_station_context_request_latency_ms_count{{operation="{operation}",transport="{transport}"}} {count}'
        )

    lines.extend(
        [
            "# HELP ai_station_context_last_request_timestamp_seconds Unix timestamp of the most recent observed request by operation.",
            "# TYPE ai_station_context_last_request_timestamp_seconds gauge",
        ]
    )
    for (operation, transport), timestamp in sorted(snapshot["last_seen_at"].items()):
        lines.append(
            f'ai_station_context_last_request_timestamp_seconds{{operation="{operation}",transport="{transport}"}} {timestamp:.3f}'
        )

    return "\n".join(lines) + "\n"


def reset_metrics_for_tests() -> None:
    with _METRICS_LOCK:
        _METRICS["requests_total"] = 0
        _METRICS["request_counts"].clear()
        _METRICS["latency_sum_ms"].clear()
        _METRICS["latency_count"].clear()
        _METRICS["last_seen_at"].clear()


class TraceContextMiddleware:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        headers = list(scope.get("headers", []))
        trace_id: str | None = None
        for key, value in headers:
            if key.lower() == b"x-trace-id":
                trace_id = value.decode("latin-1", errors="ignore").strip() or None
                break
        trace_id = trace_id or generate_trace_id()

        async def send_with_trace(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                response_headers = list(message.get("headers", []))
                if not any(key.lower() == b"x-trace-id" for key, _ in response_headers):
                    response_headers.append((b"x-trace-id", trace_id.encode("latin-1")))
                updated = dict(message)
                updated["headers"] = response_headers
                await send(updated)
                return
            await send(message)

        with bind_trace(trace_id=trace_id, transport="http"):
            await self.app(scope, receive, send_with_trace)
