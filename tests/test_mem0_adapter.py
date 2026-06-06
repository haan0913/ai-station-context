from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import mem0_adapter  # noqa: E402


class Mem0AdapterStatusTests(unittest.TestCase):
    def test_get_live_status_attempts_recovery_when_mcp_loopback_is_down(self) -> None:
        with (
            patch.object(
                mem0_adapter,
                "get_health",
                return_value={"status": "ok", "llm_model": "qwen2.5-coder:7b"},
            ),
            patch.object(
                mem0_adapter,
                "get_policy",
                return_value={"write_mode": "broad_guarded"},
            ),
            patch.object(
                mem0_adapter,
                "_mcp_http_available",
                side_effect=[False, True],
            ) as probe,
            patch.object(
                mem0_adapter,
                "_attempt_mcp_http_recovery",
                return_value=(True, "recovered"),
            ) as recover,
        ):
            status = mem0_adapter.get_live_status()

        self.assertEqual(status["status"], "ok")
        self.assertEqual(status["mcp_http_status"], "ok")
        self.assertEqual(status["mcp_recovery_note"], "recovered")
        self.assertEqual(probe.call_count, 1)
        recover.assert_called_once()

    def test_get_live_status_reports_recovery_note_when_recovery_fails(self) -> None:
        with (
            patch.object(
                mem0_adapter,
                "get_health",
                return_value={"status": "ok", "llm_model": "qwen2.5-coder:7b"},
            ),
            patch.object(
                mem0_adapter,
                "get_policy",
                return_value={"write_mode": "broad_guarded"},
            ),
            patch.object(
                mem0_adapter,
                "_mcp_http_available",
                return_value=False,
            ),
            patch.object(
                mem0_adapter,
                "_attempt_mcp_http_recovery",
                return_value=(False, "start script failed"),
            ),
        ):
            status = mem0_adapter.get_live_status()

        self.assertEqual(status["status"], "degraded")
        self.assertEqual(status["mcp_http_status"], "degraded")
        self.assertEqual(status["mcp_error"], "Mem0 MCP HTTP endpoint is unavailable.")
        self.assertEqual(status["mcp_recovery_note"], "start script failed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
