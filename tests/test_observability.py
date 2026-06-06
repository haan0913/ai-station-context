from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import context_service
import observability


class ObservabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        observability.reset_metrics_for_tests()

    def test_observe_operation_attaches_trace_and_updates_metrics(self) -> None:
        with patch.object(observability, "_write_event"):
            with observability.observe_operation("semantic_search", transport="stdio") as trace:
                payload = {"results": []}
            enriched = trace.attach(payload)

        metrics = observability.get_metrics_snapshot()
        self.assertIn("trace", enriched)
        self.assertEqual(enriched["trace"]["operation"], "semantic_search")
        self.assertIn("usage", enriched["trace"])
        self.assertGreater(enriched["trace"]["usage"]["tokens"], 0)
        self.assertEqual(metrics["requests_total"], 1)
        self.assertEqual(metrics["latency_count"][("semantic_search", "stdio")], 1)

    def test_render_prometheus_metrics_exposes_operation_counters(self) -> None:
        with patch.object(observability, "_write_event"):
            with observability.observe_operation("health", transport="http"):
                pass

        rendered = observability.render_prometheus_metrics()

        self.assertIn("ai_station_context_requests_total", rendered)
        self.assertIn('operation="health"', rendered)
        self.assertIn('transport="http"', rendered)

    def test_semantic_search_includes_timings_and_traceable_route_logging(self) -> None:
        service = context_service.ContextService()
        with patch.object(context_service, "search_filemind", return_value=[]), patch.object(
            context_service, "search_bookmarks", return_value=[]
        ), patch.object(
            context_service, "search_mem0", return_value=[]
        ), patch.object(context_service, "record_event") as record_event:
            payload = service.semantic_search(
                "canonical context layer shared qdrant",
                dataset_ids=["filemind-main", "bookmark-library"],
                limit=3,
            )

        self.assertIn("timings_ms", payload)
        self.assertIn("routing", payload["timings_ms"])
        self.assertIn("retrieval", payload["timings_ms"])
        self.assertIn("fusion", payload["timings_ms"])
        record_event.assert_called_once()
        self.assertEqual(record_event.call_args.kwargs["operation"], "semantic_search")


if __name__ == "__main__":
    unittest.main(verbosity=2)
