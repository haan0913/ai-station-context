from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "ensure_context_ready.py"
TASK_FIXTURE_PATH = PROJECT_ROOT / "tests" / "fixtures" / "task_binding_string_id.json"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _load_ensure_context_ready() -> Any:
    spec = importlib.util.spec_from_file_location("ensure_context_ready_for_test", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {SCRIPT_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ensure_context_ready: Any = _load_ensure_context_ready()


class EnsureContextReadyTaskBindingTests(unittest.TestCase):
    def test_load_task_matches_string_task_id_and_preserves_atlas_scope(self) -> None:
        task = ensure_context_ready.load_task(TASK_FIXTURE_PATH, "master", 3)

        self.assertIsNotNone(task)
        if task is None:
            return
        scope = task["metadata"]["atlas_policy"]["scope"]
        self.assertEqual(scope["allowed_files"], ["review/REWRITE_RESEARCH_2026-04.md"])
        self.assertEqual(scope["forbidden_paths"], ["filemind/"])

    def test_load_task_binds_workspace_taskmaster_task_3_scope(self) -> None:
        tasks_json = ensure_context_ready.DEFAULT_TASKS_JSON
        if not tasks_json.exists():
            self.skipTest(f"{tasks_json} is not available in this checkout")

        task = ensure_context_ready.load_task(tasks_json, "master", 3)

        self.assertIsNotNone(task)
        if task is None:
            return
        scope = task["metadata"]["atlas_policy"]["scope"]
        self.assertIn("review/REWRITE_RESEARCH_2026-04.md", scope["allowed_files"])
        self.assertIn("filemind/", scope["forbidden_paths"])


class EnsureContextReadyHttpFallbackTests(unittest.TestCase):
    @patch.object(ensure_context_ready, "wait_for_context_http")
    @patch.object(ensure_context_ready, "get_context_python", return_value=Path("C:/AI_STATION/.venv/Scripts/python.exe"))
    @patch.object(ensure_context_ready.subprocess, "run")
    def test_ensure_mcp_http_ready_falls_back_to_supervisor_when_ready_schema_never_stabilizes(
        self,
        mock_run: Mock,
        mock_get_context_python: Mock,
        mock_wait: Mock,
    ) -> None:
        mock_run.side_effect = [
            Mock(returncode=0, stdout='{"status":"ok","mode":"windows-service"}', stderr=""),
            Mock(returncode=0, stdout="stopped", stderr=""),
            Mock(returncode=0, stdout='{"status":"ok","results":[]}', stderr=""),
        ]
        mock_wait.side_effect = [
            {"status": "timeout", "ready_validation_error": "Ready payload did not expose dataset_statuses."},
            {"status": "ok"},
        ]

        payload = ensure_context_ready.ensure_mcp_http_ready()

        self.assertEqual(payload["wait_status"], "ok")
        self.assertEqual(payload["fallback_mode"], "supervisor-start")
        self.assertIn("dataset_statuses", payload["fallback_reason"])
        self.assertEqual(payload["fallback_status"], "ok")
        self.assertEqual(mock_run.call_args_list[2].args[0][0], str(mock_get_context_python.return_value))

    @patch.object(ensure_context_ready, "wait_for_context_http")
    @patch.object(ensure_context_ready.subprocess, "run")
    def test_ensure_mcp_http_ready_does_not_stop_or_fallback_when_session_start_is_active(
        self,
        mock_run: Mock,
        mock_wait: Mock,
    ) -> None:
        mock_run.return_value = Mock(
            returncode=0,
            stdout='{"status":"deferred","reason":"session-start-active"}',
            stderr="",
        )
        mock_wait.return_value = {"status": "timeout"}

        with self.assertRaises(RuntimeError) as context:
            ensure_context_ready.ensure_mcp_http_ready()

        self.assertIn("canonical AI_STATION session-start is active", str(context.exception))
        self.assertEqual(mock_run.call_count, 1)

    @patch.object(ensure_context_ready, "wait_for_context_http")
    @patch.object(ensure_context_ready.subprocess, "run")
    def test_ensure_mcp_http_ready_does_not_stop_or_fallback_when_service_restart_is_required(
        self,
        mock_run: Mock,
        mock_wait: Mock,
    ) -> None:
        mock_run.return_value = Mock(
            returncode=0,
            stdout='{"status":"deferred","reason":"windows-service-restart-required"}',
            stderr="",
        )
        mock_wait.return_value = {"status": "timeout"}

        with self.assertRaises(RuntimeError) as context:
            ensure_context_ready.ensure_mcp_http_ready()

        self.assertIn("Windows service requires an elevated restart", str(context.exception))
        self.assertEqual(mock_run.call_count, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
