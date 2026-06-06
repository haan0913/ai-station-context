from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import operations  # noqa: E402


class OperationsReadyValidationTests(unittest.TestCase):
    def test_operator_contract_accepts_process_launcher_when_service_not_preferred(
        self,
    ) -> None:
        payload = operations.validate_operator_mode_contract(
            {
                "mode": "process-launcher",
                "windows_service": {"prefer_windows_service": False},
            }
        )

        self.assertEqual(payload["status"], "ok")
        self.assertIn("process-launcher", payload["accepted_modes"])

    def test_operator_contract_requires_windows_service_when_preferred(self) -> None:
        payload = operations.validate_operator_mode_contract(
            {
                "mode": "process-launcher",
                "windows_service": {"prefer_windows_service": True},
            }
        )

        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["accepted_modes"], ["windows-service"])
        self.assertIn("prefer_windows_service=true", payload["problems"][0])

    def test_operator_contract_accepts_windows_service_when_preferred(self) -> None:
        payload = operations.validate_operator_mode_contract(
            {
                "mode": "windows-service",
                "windows_service": {"prefer_windows_service": True},
            }
        )

        self.assertEqual(payload["status"], "ok")

    def test_operator_status_uses_long_ready_timeout_and_marks_slow_ready(self) -> None:
        with (
            patch.object(
                operations,
                "get_context_http_settings",
                return_value={
                    "health_url": "http://context.test/health",
                    "ready_url": "http://context.test/ready",
                    "mcp_url": "http://context.test/mcp",
                },
            ),
            patch.object(
                operations,
                "query_windows_service_state",
                return_value={"installed": False},
            ),
            patch.object(
                operations, "query_supervisor_process_state", return_value={}
            ),
            patch.object(operations, "query_pid_process_state", return_value={}),
            patch.object(
                operations,
                "test_http_endpoint",
                side_effect=[True, True],
            ) as probe,
            patch.object(operations.time, "perf_counter", side_effect=[0.0, 6.1]),
            patch.object(
                operations, "get_context_python", return_value=Path("python.exe")
            ),
            patch.object(
                operations, "get_context_log_file", return_value=Path("context.log")
            ),
        ):
            payload = operations.query_operator_status()

        self.assertEqual(
            probe.call_args_list[1].kwargs["timeout_seconds"],
            operations.CONTEXT_READY_PROBE_TIMEOUT_SECONDS,
        )
        self.assertEqual(payload["http"]["ready_ok"], True)
        self.assertEqual(payload["http"]["ready_warning"], "slow-ready")
        self.assertEqual(payload["http"]["ready_elapsed_ms"], 6100.0)

    def test_validate_ready_payload_accepts_authoritative_shape(self) -> None:
        ok, error = operations.validate_ready_payload(
            {
                "status": "ok",
                "dataset_statuses": {
                    "mem0-memory": "ok",
                    "filemind-main": "ok",
                    "bookmark-library": "ok",
                },
                "readiness_summary": {
                    "authority_statuses": {
                        "mem0-memory": "ok",
                        "filemind-main": "ok",
                        "bookmark-library": "ok",
                    }
                },
                "plan_alignment": {"status": "ok"},
            }
        )

        self.assertTrue(ok)
        self.assertIsNone(error)

    @patch.object(operations, "time")
    @patch.object(operations, "get_context_http_settings")
    @patch.object(operations, "test_http_endpoint", return_value=True)
    @patch.object(operations.requests, "get")
    def test_wait_for_context_http_rejects_stale_ready_payload(
        self,
        mock_get: Mock,
        _mock_health: Mock,
        mock_settings: Mock,
        mock_time: Mock,
    ) -> None:
        mock_settings.return_value = {
            "health_url": "http://context.test/health",
            "ready_url": "http://context.test/ready",
            "mcp_url": "http://context.test/mcp",
        }
        stale_response = Mock(status_code=200)
        stale_response.json.return_value = {
            "status": "ok",
            "dataset_statuses": {},
            "readiness_summary": {"overall_status": "ok"},
            "plan_alignment": {"status": "unknown", "summary": {}},
        }
        mock_get.return_value = stale_response
        mock_time.time.side_effect = [0.0, 0.25, 1.25]
        mock_time.sleep.return_value = None

        payload = operations.wait_for_context_http(
            require_ready=True, timeout_seconds=1
        )

        self.assertEqual(payload["status"], "timeout")
        self.assertIn("dataset_statuses", payload["ready_validation_error"])

    @patch.object(operations, "time")
    @patch.object(operations, "get_context_http_settings")
    @patch.object(operations, "test_http_endpoint", return_value=True)
    @patch.object(operations.requests, "get")
    def test_wait_for_context_http_accepts_authoritative_ready_payload(
        self,
        mock_get: Mock,
        _mock_health: Mock,
        mock_settings: Mock,
        mock_time: Mock,
    ) -> None:
        mock_settings.return_value = {
            "health_url": "http://context.test/health",
            "ready_url": "http://context.test/ready",
            "mcp_url": "http://context.test/mcp",
        }
        ready_response = Mock(status_code=200)
        ready_response.json.return_value = {
            "status": "ok",
            "dataset_statuses": {
                "mem0-memory": "ok",
                "filemind-main": "ok",
                "bookmark-library": "ok",
            },
            "readiness_summary": {
                "authority_statuses": {
                    "mem0-memory": "ok",
                    "filemind-main": "ok",
                    "bookmark-library": "ok",
                }
            },
            "plan_alignment": {
                "status": "ok",
                "summary": {"passes": 1, "warnings": 0, "failures": 0},
            },
        }
        mock_get.return_value = ready_response
        mock_time.time.side_effect = [0.0, 0.25]
        mock_time.sleep.return_value = None

        payload = operations.wait_for_context_http(
            require_ready=True, timeout_seconds=1
        )

        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["ready_validation"], "authoritative")


if __name__ == "__main__":
    unittest.main(verbosity=2)
