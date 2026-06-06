from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import context_service
from fusion import weighted_rrf_fuse


class FusionTests(unittest.TestCase):
    def test_weighted_rrf_prefers_authoritative_source_over_higher_raw_score(self) -> None:
        results = weighted_rrf_fuse(
            {
                "filemind-main": [
                    {
                        "document_id": "filemind::0::C:/AI_STATION/hub/docs/context/CURRENT_CONTEXT_STATUS.md",
                        "dataset_id": "filemind-main",
                        "score": 0.19,
                        "snippet": "Canonical context status",
                        "source_path_or_url": "C:/AI_STATION/hub/docs/context/CURRENT_CONTEXT_STATUS.md",
                    }
                ],
                "bookmark-library": [
                    {
                        "document_id": "bookmark::123",
                        "dataset_id": "bookmark-library",
                        "score": 0.97,
                        "snippet": "Saved external thread",
                        "source_path_or_url": "https://x.com/i/web/status/123",
                    }
                ],
            },
            limit=2,
        )

        self.assertEqual(results[0]["dataset_id"], "filemind-main")
        self.assertGreater(results[0]["fusion_score"], results[1]["fusion_score"])
        self.assertEqual(results[0]["score"], 0.19)
        self.assertEqual(results[1]["score"], 0.97)

    def test_context_service_semantic_search_reports_fusion_metadata(self) -> None:
        service = context_service.ContextService()
        with patch.object(
            context_service,
            "search_filemind",
            return_value=[
                {
                    "document_id": "filemind::0::C:/AI_STATION/hub/docs/context/CURRENT_CONTEXT_STATUS.md",
                    "dataset_id": "filemind-main",
                    "score": 0.22,
                    "snippet": "Canonical context status",
                    "source_path_or_url": "C:/AI_STATION/hub/docs/context/CURRENT_CONTEXT_STATUS.md",
                    "metadata": {},
                }
            ],
        ), patch.object(
            context_service,
            "search_bookmarks",
            return_value=[
                {
                    "document_id": "bookmark::123",
                    "dataset_id": "bookmark-library",
                    "score": 0.98,
                    "snippet": "Saved external thread",
                    "source_path_or_url": "https://x.com/i/web/status/123",
                    "metadata": {},
                }
            ],
        ):
            payload = service.semantic_search(
                "canonical context layer shared qdrant architecture",
                dataset_ids=["filemind-main", "bookmark-library"],
                limit=2,
            )

        self.assertEqual(payload["fusion"]["strategy"], "weighted_rrf")
        self.assertEqual(payload["results"][0]["dataset_id"], "filemind-main")
        self.assertIn("fusion_score", payload["results"][0])
        self.assertEqual(payload["results"][0]["metadata"]["fusion"]["strategy"], "weighted_rrf")


if __name__ == "__main__":
    unittest.main(verbosity=2)
