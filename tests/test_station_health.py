from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from station_health import (  # noqa: E402
    check_context_ready,
    check_station_session,
    check_mem0_service_smoke,
    check_taskmaster_cli,
    check_taskmaster_tasks,
    http_json_probe,
)


class StationHealthTests(unittest.TestCase):
    def test_station_session_health_details_exclude_runtime_dependency_status(self) -> None:
        session_payload = {
            "status": "ok",
            "generated_at": "2026-05-18T12:00:00-04:00",
            "station": {
                "services": {
                    "qdrant-shared": {"status": "ok"},
                    "mem0-memory": {"status": "ok"},
                    "filemind-api": {"status": "ok"},
                    "ai-station-context": {"status": "ok"},
                }
            },
            "ollama": {"status": "ok"},
            "issues": [],
            "commands": {},
        }

        with patch("station_health.build_session_status", return_value=session_payload):
            payload = check_station_session()

        self.assertEqual(payload["status"], "ok")
        self.assertEqual(
            set(payload["details"]),
            {"generated_at", "service_statuses", "ollama", "issues", "commands"},
        )
        self.assertEqual(payload["details"]["ollama"]["status"], "ok")

    def test_http_json_probe_retries_transient_timeout(self) -> None:
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"status": "ok"}

        with (
            patch("station_health.time.sleep"),
            patch(
                "station_health.requests.get",
                side_effect=[requests.Timeout("slow warmup"), response],
            ) as get,
        ):
            payload = http_json_probe("http://127.0.0.1:8070/health", timeout_seconds=12, attempts=2)

        self.assertTrue(payload["ok"])
        self.assertEqual(payload["attempt"], 2)
        self.assertEqual(get.call_count, 2)

    def test_context_ready_slow_success_is_warning_not_error(self) -> None:
        with (
            patch(
                "station_health.get_context_http_settings",
                return_value={
                    "health_url": "http://127.0.0.1:8070/health",
                    "ready_url": "http://127.0.0.1:8070/ready",
                },
            ),
            patch("station_health.http_json_probe", return_value={"ok": True}),
            patch("station_health.probe_ready_payload", return_value=(True, None)),
            patch(
                "station_health.query_operator_status",
                return_value={
                    "mode": "process-launcher",
                    "windows_service": {},
                    "http": {},
                },
            ),
            patch("station_health.time.perf_counter", side_effect=[0.0, 6.2]),
        ):
            payload = check_context_ready()

        self.assertEqual(payload["status"], "warning")
        self.assertIn("slow-ready", payload["summary"])
        self.assertEqual(payload["details"]["ready_probe"]["timeout_seconds"], 30)

    def test_taskmaster_dependency_drift_is_warning_by_default_and_strict_error(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        tasks_json = Path(temp_dir.name) / "tasks.json"
        tasks_json.write_text(
            json.dumps({"master": {"tasks": [{"id": 2, "dependencies": [1]}]}}),
            encoding="utf-8",
        )

        default_payload = check_taskmaster_tasks(tasks_json)
        strict_payload = check_taskmaster_tasks(tasks_json, strict=True)

        self.assertEqual(default_payload["status"], "warning")
        self.assertEqual(strict_payload["status"], "error")
        self.assertEqual(default_payload["details"]["invalid"][0]["issue"], "missing dependency")

    def test_taskmaster_dependency_sanity_accepts_string_ids(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        tasks_json = Path(temp_dir.name) / "tasks.json"
        tasks_json.write_text(
            json.dumps({"master": {"tasks": [{"id": "5", "dependencies": []}, {"id": "6", "dependencies": ["5"]}]}}),
            encoding="utf-8",
        )

        payload = check_taskmaster_tasks(tasks_json)

        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["details"]["invalid"], [])

    def test_taskmaster_cli_resolves_windows_cmd_shim(self) -> None:
        completed = subprocess_completed = Mock()
        subprocess_completed.returncode = 0
        subprocess_completed.stdout = "Dependencies are valid"
        subprocess_completed.stderr = ""

        with (
            patch("station_health.shutil.which", return_value=r"C:\Users\amirk\AppData\Roaming\npm\task-master.CMD"),
            patch("station_health.subprocess.run", return_value=completed) as run,
        ):
            payload = check_taskmaster_cli()

        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["details"]["executable"], r"C:\Users\amirk\AppData\Roaming\npm\task-master.CMD")
        self.assertEqual(run.call_args.args[0][0], r"C:\Users\amirk\AppData\Roaming\npm\task-master.CMD")

    def test_mem0_service_smoke_passes_when_client_reports_ok(self) -> None:
        completed = Mock()
        completed.returncode = 0
        completed.stdout = json.dumps(
            {
                "ok": True,
                "smoke_id": "mem0-service-smoke-test",
                "checks": {
                    "memory_id": "memory-id",
                    "search_match": True,
                    "list_match": True,
                },
                "steps": {
                    "cleanup": {
                        "status": "deleted",
                    },
                },
            }
        )
        completed.stderr = ""

        with patch("station_health.subprocess.run", return_value=completed) as run:
            payload = check_mem0_service_smoke()

        self.assertEqual(payload["status"], "ok")
        self.assertIn("add/search/list/cleanup", payload["summary"])
        self.assertEqual(payload["details"]["smoke_id"], "mem0-service-smoke-test")
        self.assertEqual(payload["details"]["cleanup_status"], "deleted")
        self.assertEqual(run.call_args.args[0][-1], "smoke")

    def test_mem0_service_smoke_reports_client_failure(self) -> None:
        completed = Mock()
        completed.returncode = 1
        completed.stdout = json.dumps(
            {
                "ok": False,
                "smoke_id": "mem0-service-smoke-test",
                "error": "Smoke memory was not found by both search and list.",
                "checks": {
                    "search_match": False,
                    "list_match": False,
                },
            }
        )
        completed.stderr = ""

        with patch("station_health.subprocess.run", return_value=completed):
            payload = check_mem0_service_smoke()

        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["details"]["returncode"], 1)
        self.assertFalse(payload["details"]["payload_ok"])
        self.assertIn("not found", payload["details"]["payload_error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
