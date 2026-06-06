from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import context_service  # noqa: E402
import filemind_adapter  # noqa: E402


class FileMindAdapterTests(unittest.TestCase):
    def test_context_query_bias_prefers_canonical_docs(self) -> None:
        canonical_bias = filemind_adapter._score_path_bias(
            "hub/docs/context/CURRENT_CONTEXT_STATUS.md",
            category="documentation",
            file_type=".md",
            query="canonical context layer shared qdrant architecture",
        )
        duplicate_bias = filemind_adapter._score_path_bias(
            "review/duplicates/projects/repos/filemind/docs/RESEARCH_PROMPT_CHUNKING_STRATEGY.md",
            category="documentation",
            file_type=".md",
            query="canonical context layer shared qdrant architecture",
        )

        self.assertGreater(canonical_bias, duplicate_bias)

    def test_context_query_bias_penalizes_research_and_proof_paths(self) -> None:
        canonical_bias = filemind_adapter._score_path_bias(
            "hub/docs/context/CURRENT_CONTEXT_STATUS.md",
            category="documentation",
            file_type=".md",
            query="one semantic front door shared qdrant canonical context layer",
        )
        research_bias = filemind_adapter._score_path_bias(
            "hub/research/claudedocs/research_vector_dbs_local_indexing_20260407.md",
            category="documentation",
            file_type=".md",
            query="one semantic front door shared qdrant canonical context layer",
        )
        proof_bias = filemind_adapter._score_path_bias(
            "projects/turboquant_plus/proof/niah/niah_boundary_v/niah_boundary_v_20260329.md",
            category="research",
            file_type=".md",
            query="one semantic front door shared qdrant canonical context layer",
        )

        self.assertGreater(canonical_bias, research_bias)
        self.assertGreater(canonical_bias, proof_bias)

    def test_dedupe_payload_keeps_higher_scoring_copy(self) -> None:
        canonical = {
            "score": 0.92,
            "snippet": "## Context status packet",
            "source_path_or_url": "C:/AI_STATION/hub/docs/context/CURRENT_CONTEXT_STATUS.md",
        }
        duplicate = {
            "score": 0.21,
            "snippet": "## Context status packet",
            "source_path_or_url": "C:/AI_STATION/review/duplicates/hub/docs/context/CURRENT_CONTEXT_STATUS.md",
        }

        result = filemind_adapter._dedupe_payload([duplicate, canonical])

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["source_path_or_url"], canonical["source_path_or_url"])

    def test_context_query_base_score_caps_raw_outliers_and_penalizes_empty_hits(self) -> None:
        canonical_score = filemind_adapter._base_score(
            0.33,
            query="canonical context layer shared qdrant architecture",
            snippet="## Context status",
            category="documentation",
            file_type=".md",
        )
        empty_outlier_score = filemind_adapter._base_score(
            18.7,
            query="canonical context layer shared qdrant architecture",
            snippet="",
            category="",
            file_type="",
        )

        self.assertGreater(canonical_score, empty_outlier_score)

    def test_context_queries_add_documentation_search_variant_without_broad_expansion(self) -> None:
        specs = filemind_adapter._search_specs(
            "canonical context layer shared qdrant architecture",
            filters={},
            candidate_limit=72,
        )

        self.assertEqual(specs[0]["category"], None)
        self.assertTrue(any(spec.get("category") == "documentation" for spec in specs[1:]))
        self.assertFalse(any("ai_station mem0 filemind handoff qdrant" in spec["query"] for spec in specs[1:]))

    def test_file_lookup_terms_disable_synthetic_authority_docs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            doc = root / "hub/docs/context/CURRENT_CONTEXT_STATUS.md"
            doc.parent.mkdir(parents=True, exist_ok=True)
            doc.write_text("# Current Context Status\n\nshared qdrant context\n", encoding="utf-8")

            with patch.object(filemind_adapter, "AI_STATION_ROOT", root), patch.object(
                filemind_adapter, "AUTHORITY_DOC_CANDIDATES", ("hub/docs/context/CURRENT_CONTEXT_STATUS.md",)
            ):
                payload = filemind_adapter._authority_doc_payload(
                    "Find AGENT_STACK_INVENTORY.md for the AI_STATION agent stack inventory.",
                    filters={},
                )

        self.assertEqual(payload, [])

    def test_authority_doc_payload_surfaces_current_context_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            doc = root / "hub/docs/context/CURRENT_CONTEXT_STATUS.md"
            doc.parent.mkdir(parents=True, exist_ok=True)
            doc.write_text(
                "# Current Context Status\n\n## Services\n\n- qdrant-shared: http://127.0.0.1:6333\n- ai-station-context: ok\n",
                encoding="utf-8",
            )

            with patch.object(filemind_adapter, "AI_STATION_ROOT", root), patch.object(
                filemind_adapter, "AUTHORITY_DOC_CANDIDATES", ("hub/docs/context/CURRENT_CONTEXT_STATUS.md",)
            ):
                payload = filemind_adapter._authority_doc_payload(
                    "canonical context layer shared qdrant architecture",
                    filters={},
                )

        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]["source_path_or_url"], str(doc.resolve()))
        self.assertIn("qdrant-shared", payload[0]["snippet"])

    def test_enrich_payload_snippets_refreshes_context_docs_from_filesystem(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            doc = root / "hub/docs/HANDOFF.md"
            doc.parent.mkdir(parents=True, exist_ok=True)
            doc.write_text(
                "# AI_STATION Session Handoff\n\n## FileMind Live State\n\n- Shared Qdrant target: http://127.0.0.1:6333\n- Retrieval truth path restored.\n",
                encoding="utf-8",
            )
            item = {
                "score": 0.4,
                "snippet": "",
                "source_path_or_url": str(doc.resolve()),
                "metadata": {},
            }

            with patch.object(filemind_adapter, "AI_STATION_ROOT", root):
                enriched = filemind_adapter._enrich_payload_snippets(
                    [item],
                    "shared qdrant truth path filemind retrieval",
                )

        self.assertEqual(len(enriched), 1)
        self.assertIn("Shared Qdrant target", enriched[0]["snippet"])
        self.assertGreater(enriched[0]["score"], item["score"])

    def test_warmup_retry_due_for_stale_degraded_state(self) -> None:
        state = {
            "status": "degraded",
            "completed_at": time.time() - 120,
        }

        self.assertTrue(filemind_adapter._warmup_retry_due(state))

    def test_mark_warmup_ready_clears_error_state(self) -> None:
        original_state = filemind_adapter.get_warmup_state()
        try:
            with filemind_adapter._WARMUP_LOCK:
                filemind_adapter._WARMUP_STATE.update(
                    {
                        "status": "degraded",
                        "started_at": None,
                        "completed_at": None,
                        "elapsed_ms": None,
                        "error": "offline cache miss",
                    }
                )

            updated = filemind_adapter._mark_warmup_ready(started_perf=time.perf_counter() - 0.01)

            self.assertEqual(updated["status"], "ready")
            self.assertIsNone(updated["error"])
            self.assertIsNotNone(updated["completed_at"])
        finally:
            with filemind_adapter._WARMUP_LOCK:
                filemind_adapter._WARMUP_STATE.clear()
                filemind_adapter._WARMUP_STATE.update(original_state)

    def test_reranking_default_comes_from_filemind_config_and_can_be_overridden(self) -> None:
        import filemind.config as filemind_config

        with patch.object(filemind_config.config, "enable_reranking", True):
            self.assertTrue(filemind_adapter._resolve_reranking_enabled({}))
        with patch.object(filemind_config.config, "enable_reranking", True):
            self.assertFalse(filemind_adapter._resolve_reranking_enabled({"reranking": False}))
        with patch.object(filemind_config.config, "enable_reranking", False):
            self.assertTrue(filemind_adapter._resolve_reranking_enabled({"rerank": True}))

    def test_reranking_filter_parses_string_booleans(self) -> None:
        self.assertFalse(filemind_adapter._resolve_reranking_enabled({"reranking": "false"}))
        self.assertFalse(filemind_adapter._resolve_reranking_enabled({"rerank": "0"}))
        self.assertTrue(filemind_adapter._resolve_reranking_enabled({"rerank": "true"}))


class ContextServiceTests(unittest.TestCase):
    def test_context_queries_prefer_filemind_dataset(self) -> None:
        service = context_service.ContextService()

        route = service.explain_routing("canonical context layer shared qdrant architecture")

        self.assertEqual(route["route_kind"], "dataset")
        self.assertEqual(route["datasets"], ["filemind-main"])

    def test_context_lanes_include_obsidian_qmd_and_notebooklm(self) -> None:
        service = context_service.ContextService()

        manifest = service.list_context_lanes(
            readiness={
                "mem0-memory": {"status": "ok"},
                "filemind-main": {"status": "ok"},
                "bookmark-library": {"status": "ok"},
            }
        )

        lane_ids = [lane["lane_id"] for lane in manifest["lanes"]]
        self.assertIn("obsidian-qmd", lane_ids)
        self.assertIn("notebooklm", lane_ids)
        self.assertEqual(manifest["routing_policy"]["obsidian-qmd"]["execution"], "agent_cli")

    def test_obsidian_and_notebooklm_queries_route_to_direct_context_lanes(self) -> None:
        service = context_service.ContextService()

        route = service.explain_routing("qmd search Obsidian vault for a NotebookLM source pack")

        self.assertEqual(route["route_kind"], "context_lane")
        self.assertEqual(route["lanes"], ["obsidian-qmd", "notebooklm"])
        self.assertIn("filemind-main", route["fallback_datasets"])

    def test_semantic_search_advises_context_lane_without_dataset_calls(self) -> None:
        service = context_service.ContextService()
        with patch.object(
            context_service,
            "search_filemind",
            side_effect=AssertionError("FileMind should not run"),
        ), patch.object(
            context_service,
            "search_bookmarks",
            side_effect=AssertionError("Bookmarks should not run"),
        ):
            payload = service.semantic_search("qmd search Obsidian vault for the FileMind recovery note", limit=3)

        self.assertEqual(payload["route"]["route_kind"], "context_lane")
        self.assertEqual(payload["used_datasets"], [])
        self.assertEqual(payload["fusion"]["strategy"], "context_lane_advisory")
        self.assertIn("obsidian-qmd", payload["advisory"]["lanes"])

    def test_memory_queries_recall_mem0_results_through_gateway(self) -> None:
        service = context_service.ContextService()
        with patch.object(
            context_service,
            "search_mem0",
            return_value=[
                {
                    "document_id": "memory::amir::-::abc123",
                    "dataset_id": "mem0-memory",
                    "score": 0.91,
                    "snippet": "We decided to keep Mem0 read-only through the gateway.",
                    "source_path_or_url": "mem0://abc123",
                    "metadata": {},
                }
            ],
        ):
            payload = service.semantic_search(
                "what did we decide about memory routing",
                limit=3,
            )

        self.assertEqual(payload["route"]["route_kind"], "memory")
        self.assertEqual(payload["used_datasets"], ["mem0-memory"])
        self.assertEqual(payload["results"][0]["dataset_id"], "mem0-memory")

    def test_explicit_dataset_ids_override_route_hint(self) -> None:
        service = context_service.ContextService()
        with patch.object(context_service, "search_filemind", return_value=[]), patch.object(
            context_service, "search_bookmarks", return_value=[]
        ):
            payload = service.semantic_search(
                "canonical context layer shared qdrant",
                dataset_ids=["filemind-main"],
                limit=3,
            )

        self.assertEqual(payload["route"]["route_kind"], "dataset")
        self.assertEqual(payload["route"]["datasets"], ["filemind-main"])
        self.assertEqual(payload["used_datasets"], ["filemind-main"])

    def test_semantic_routing_can_select_workspace_without_keyword_match(self) -> None:
        service = context_service.ContextService()
        with patch.object(
            service._semantic_router,
            "route",
            return_value={
                "label": "workspace",
                "confidence": 0.78,
                "matched_exemplar": "where is the readme for the context service",
                "backend": "test",
                "status": "ok",
            },
        ):
            route = service.explain_routing("show me the front door implementation details")

        self.assertEqual(route["datasets"], ["filemind-main"])
        self.assertEqual(route["signal"], "semantic")
        self.assertGreaterEqual(route["confidence"], 0.78)

    def test_explicit_mem0_dataset_id_uses_memory_proxy(self) -> None:
        service = context_service.ContextService()
        with patch.object(
            context_service,
            "search_mem0",
            return_value=[
                {
                    "document_id": "memory::amir::-::abc123",
                    "dataset_id": "mem0-memory",
                    "score": 0.88,
                    "snippet": "Durable memory hit",
                    "source_path_or_url": "mem0://abc123",
                    "metadata": {},
                }
            ],
        ):
            payload = service.semantic_search(
                "qdrant memory decision",
                dataset_ids=["mem0-memory"],
                limit=3,
            )

        self.assertEqual(payload["used_datasets"], ["mem0-memory"])
        self.assertEqual(payload["results"][0]["dataset_id"], "mem0-memory")

    def test_low_confidence_semantic_routing_falls_back_to_multi_dataset(self) -> None:
        service = context_service.ContextService()
        with patch.object(
            service._semantic_router,
            "route",
            return_value={
                "label": "research",
                "confidence": 0.22,
                "matched_exemplar": "find reference material on semantic routing",
                "backend": "test",
                "status": "ok",
            },
        ):
            route = service.explain_routing("transformers")

        self.assertEqual(route["datasets"], ["filemind-main", "bookmark-library"])
        self.assertEqual(route["signal"], "semantic")
        self.assertLess(route["confidence"], 0.35)

    def test_research_queries_keep_bookmark_dataset(self) -> None:
        service = context_service.ContextService()

        route = service.explain_routing("bookmark research thread about shared qdrant architecture")

        self.assertEqual(route["route_kind"], "dataset")
        self.assertIn("bookmark-library", route["datasets"])

    def test_list_datasets_includes_mem0_read_proxy(self) -> None:
        service = context_service.ContextService()
        with patch.object(
            context_service,
            "get_mem0_manifest",
            return_value={"dataset_id": "mem0-memory", "status": {"status": "ok"}},
        ):
            payload = service.list_datasets()

        dataset_ids = [item["dataset_id"] for item in payload["datasets"]]
        self.assertIn("mem0-memory", dataset_ids)

    def test_failed_adapter_returns_degraded_partial_results(self) -> None:
        service = context_service.ContextService()
        with patch.object(
            context_service,
            "search_filemind",
            side_effect=RuntimeError("filemind down"),
        ), patch.object(
            context_service,
            "search_bookmarks",
            return_value=[
                {
                    "document_id": "bookmark::123",
                    "dataset_id": "bookmark-library",
                    "score": 0.88,
                    "snippet": "Bookmark survives",
                    "source_path_or_url": "https://x.com/i/web/status/123",
                    "metadata": {},
                }
            ],
        ):
            payload = service.semantic_search(
                "hybrid retrieval",
                dataset_ids=["filemind-main", "bookmark-library"],
                limit=3,
            )

        self.assertEqual(payload["status"], "degraded")
        self.assertEqual(len(payload["warnings"]), 1)
        self.assertEqual(payload["results"][0]["dataset_id"], "bookmark-library")

    def test_open_circuit_skips_repeated_failing_adapter(self) -> None:
        service = context_service.ContextService()
        service._adapter_breakers["filemind-main"].failure_threshold = 1
        service._adapter_breakers["filemind-main"].recovery_timeout_seconds = 999
        with patch.object(
            context_service,
            "search_filemind",
            side_effect=RuntimeError("boom"),
        ) as failing_search:
            first = service.semantic_search("context code", dataset_ids=["filemind-main"], limit=3)
            second = service.semantic_search("context code", dataset_ids=["filemind-main"], limit=3)

        self.assertEqual(failing_search.call_count, 1)
        self.assertEqual(first["status"], "degraded")
        self.assertEqual(second["status"], "degraded")
        self.assertTrue(any("circuit is open" in warning for warning in second["warnings"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
