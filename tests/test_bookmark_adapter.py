from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import bookmark_adapter


class BookmarkAdapterStatusTests(unittest.TestCase):
    def test_get_live_status_degrades_when_qdrant_probe_fails(self) -> None:
        con = MagicMock()
        first = MagicMock()
        second = MagicMock()
        third = MagicMock()
        first.fetchone.return_value = (12,)
        second.fetchone.return_value = (34,)
        third.fetchone.return_value = (21,)
        con.execute.side_effect = [first, second, third]

        with patch.object(bookmark_adapter, "connect_db", return_value=con), patch.object(
            bookmark_adapter,
            "ensure_semantic_schema",
        ), patch.object(
            bookmark_adapter,
            "_get_client",
            side_effect=RuntimeError("connection refused"),
        ):
            status = bookmark_adapter.get_live_status()

        self.assertEqual(status["status"], "degraded")
        self.assertEqual(status["library_items"], 12)
        self.assertEqual(status["indexed_chunks"], 21)
        self.assertIn("semantic store unavailable", status["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
