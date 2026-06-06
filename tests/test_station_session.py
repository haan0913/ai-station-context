from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from station_session import (
    SessionStartLock,
    _service_health_issues,
    describe_lock,
    detect_duplicate_listener_issues,
    ensure_dependency_supervisor_watch,
    ensure_ollama_ready,
    run_session_start,
)


class StationSessionTests(unittest.TestCase):
    def test_detect_duplicate_listener_issues_reports_native_qdrant_http_port(self) -> None:
        def fake_listening_pids(port: int) -> list[int]:
            return [101, 202] if port == 6333 else []

        with patch("station_session._listening_pids", side_effect=fake_listening_pids):
            issues = detect_duplicate_listener_issues()

        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["severity"], "error")
        self.assertEqual(issues[0]["id"], "qdrant-shared-http-listener-duplicates")
        self.assertEqual(issues[0]["details"]["port"], 6333)

    def test_session_start_lock_replaces_stale_lock(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        lock_path = Path(temp_dir.name) / "session_start.lock"
        lock_path.write_text('{"pid": 999999, "started_at": "2026-04-22T10:00:00-04:00"}\n', encoding="utf-8")

        with patch("station_session.process_exists", return_value=False):
            lock = SessionStartLock(path=lock_path)
            payload = lock.acquire()
            self.addCleanup(lock.release)

        self.assertEqual(payload["pid"], os.getpid())
        self.assertTrue(lock_path.exists())

    def test_describe_lock_marks_long_running_owner_as_stuck(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        lock_path = Path(temp_dir.name) / "session_start.lock"
        lock_path.write_text(
            '{"pid": 12345, "started_at": "2026-04-22T10:00:00-04:00"}\n',
            encoding="utf-8",
        )

        with patch("station_session.process_exists", return_value=True):
            payload = describe_lock(lock_path, label="session-start", stuck_after_seconds=1)

        self.assertEqual(payload["status"], "stuck")
        self.assertEqual(payload["pid"], 12345)
        self.assertIn("age_seconds", payload)

    def test_session_start_lock_can_repair_verified_stuck_owner(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        lock_path = Path(temp_dir.name) / "session_start.lock"
        lock_path.write_text(
            '{"pid": 12345, "started_at": "2026-04-22T10:00:00-04:00", "command": "context_ops.py session-start"}\n',
            encoding="utf-8",
        )

        with (
            patch("station_session.process_exists", return_value=True),
            patch("station_session._is_our_session_start_process", return_value=True),
            patch("station_session._terminate_process_tree") as terminate,
        ):
            lock = SessionStartLock(path=lock_path, stuck_after_seconds=1, repair_stuck=True)
            payload = lock.acquire()
            self.addCleanup(lock.release)

        terminate.assert_called_once_with(12345)
        self.assertEqual(payload["pid"], os.getpid())

    def test_dependency_supervisor_uses_dedicated_pid_file_when_running(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        pid_file = Path(temp_dir.name) / "dependency_supervisor.pid"
        state_file = Path(temp_dir.name) / "station_supervisor_state.json"
        pid_file.write_text("24680\n", encoding="utf-8")
        state_file.write_text(
            '{"managed_services": ["qdrant-shared", "mem0-memory", "filemind-api", "ai-station-context"]}\n',
            encoding="utf-8",
        )

        with (
            patch("station_session.get_dependency_supervisor_pid_file", return_value=pid_file),
            patch("station_session.get_context_supervisor_state_file", return_value=state_file),
            patch("station_session.process_exists", return_value=True),
        ):
            payload = ensure_dependency_supervisor_watch()

        self.assertEqual(payload["status"], "already-running")
        self.assertEqual(payload["pid"], 24680)
        self.assertEqual(payload["pid_file"], str(pid_file))

    def test_dependency_supervisor_start_passes_dedicated_pid_file(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        root = Path(temp_dir.name)
        pid_file = root / "dependency_supervisor.pid"
        log_dir = root / "logs"
        process = Mock(pid=24681)

        with (
            patch("station_session.get_dependency_supervisor_pid_file", return_value=pid_file),
            patch("station_session.process_exists", return_value=False),
            patch("station_session.ensure_context_dirs", return_value=SimpleNamespace(log_dir=log_dir)),
            patch(
                "station_session.get_context_python",
                return_value=Path("C:/AI_STATION/venvs/semantic-core/Scripts/python.exe"),
            ),
            patch("station_session.subprocess.Popen", return_value=process) as popen,
        ):
            payload = ensure_dependency_supervisor_watch()

        self.assertEqual(payload["status"], "started")
        self.assertEqual(payload["pid"], 24681)
        self.assertEqual(payload["pid_file"], str(pid_file))
        self.assertEqual(pid_file.read_text(encoding="utf-8").strip(), "24681")
        command = popen.call_args.args[0]
        self.assertIn("--pid-file", command)
        self.assertEqual(command[command.index("--pid-file") + 1], str(pid_file))
        self.assertIn("--service", command)
        self.assertIn("ai-station-context", command)

    def test_ensure_ollama_ready_starts_detached_from_session_process_tree(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        ollama_exe = Path(temp_dir.name) / "ollama.exe"
        ollama_exe.write_text("", encoding="utf-8")

        with (
            patch("station_session.query_ollama_status", side_effect=[{"status": "error"}, {"status": "ok"}]),
            patch("station_session._ollama_candidates", return_value=[ollama_exe]),
            patch("station_session.subprocess.Popen") as popen,
            patch("station_session.time.sleep"),
        ):
            payload = ensure_ollama_ready(timeout_s=2)

        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["startup"], "started")
        creationflags = popen.call_args.kwargs["creationflags"]
        new_group = getattr(__import__("subprocess"), "CREATE_NEW_PROCESS_GROUP", 0)
        detached = getattr(__import__("subprocess"), "DETACHED_PROCESS", 0)
        if new_group:
            self.assertTrue(creationflags & new_group)
        if detached:
            self.assertTrue(creationflags & detached)

    def test_dependency_supervisor_replaces_running_watch_with_wrong_service_set(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        root = Path(temp_dir.name)
        pid_file = root / "dependency_supervisor.pid"
        state_file = root / "station_supervisor_state.json"
        log_dir = root / "logs"
        pid_file.write_text("24680\n", encoding="utf-8")
        state_file.write_text(
            '{"managed_services": ["qdrant-shared", "mem0-memory", "filemind-api"]}\n',
            encoding="utf-8",
        )
        process = Mock(pid=24681)

        with (
            patch("station_session.get_dependency_supervisor_pid_file", return_value=pid_file),
            patch("station_session.get_context_supervisor_state_file", return_value=state_file),
            patch("station_session.process_exists", side_effect=[True, False]),
            patch("station_session._terminate_process_tree") as terminate,
            patch("station_session.time.sleep"),
            patch("station_session.ensure_context_dirs", return_value=SimpleNamespace(log_dir=log_dir)),
            patch(
                "station_session.get_context_python",
                return_value=Path("C:/AI_STATION/venvs/semantic-core/Scripts/python.exe"),
            ),
            patch("station_session.subprocess.Popen", return_value=process) as popen,
        ):
            payload = ensure_dependency_supervisor_watch()

        terminate.assert_called_once_with(24680)
        self.assertEqual(payload["status"], "started")
        command = popen.call_args.args[0]
        self.assertIn("ai-station-context", command)

    def test_service_health_issue_names_degraded_upstream_dependency(self) -> None:
        station = {
            "services": {
                "qdrant-shared": {"status": "failed", "last_error": "native Qdrant sidecar unavailable"},
                "filemind-api": {
                    "status": "failed",
                    "depends_on": ["qdrant-shared"],
                    "checks": [{"url": "http://127.0.0.1:8072/api/health", "ok": False}],
                },
            }
        }

        issues = _service_health_issues(station)
        filemind_issue = next(issue for issue in issues if issue["id"] == "filemind-api-health")

        self.assertIn("upstream dependency qdrant-shared=failed", filemind_issue["summary"])
        self.assertEqual(filemind_issue["upstream_dependencies"][0]["service_id"], "qdrant-shared")
        self.assertIn("start_ai_station_session.cmd", filemind_issue["recovery"])

    def test_service_health_issues_reports_slow_ready_warning_without_failure(self) -> None:
        station = {
            "services": {
                "qdrant-shared": {"status": "ok", "checks": []},
                "mem0-memory": {"status": "ok", "checks": []},
                "filemind-api": {"status": "ok", "checks": []},
                "ai-station-context": {
                    "status": "ok",
                    "checks": [
                        {"url": "http://127.0.0.1:8070/health", "ok": True},
                        {
                            "url": "http://127.0.0.1:8070/ready",
                            "ok": True,
                            "warning": "slow-ready",
                            "severity": "warning",
                            "summary": (
                                "ai-station-context ready probe was slow-ready "
                                "but successful (6.4s > 5.0s)."
                            ),
                        },
                    ],
                }
            }
        }

        issues = _service_health_issues(station)

        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["severity"], "warning")
        self.assertIn("slow-ready", issues[0]["summary"])

    def test_run_session_start_reports_after_status_after_lock_release(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        lock_path = Path(temp_dir.name) / "session_start.lock"
        lock_observations: list[bool] = []

        def fake_build_session_status() -> dict[str, object]:
            lock_observations.append(lock_path.exists())
            return {"status": "ok", "issues": []}

        supervisor = Mock()
        supervisor.ensure_service_started.return_value = {"status": "already-healthy"}

        with (
            patch("station_session.get_session_start_lock_path", return_value=lock_path),
            patch("station_session.build_session_status", side_effect=fake_build_session_status),
            patch("station_session.ensure_ollama_ready", return_value={"status": "ok"}),
            patch("station_session.StationSupervisor", return_value=supervisor),
            patch("station_session.ensure_dependency_supervisor_watch", return_value={"status": "already-running"}),
        ):
            payload = run_session_start()

        self.assertEqual(payload["status"], "ok")
        self.assertEqual(lock_observations, [True, False])
        self.assertFalse(lock_path.exists())
        self.assertEqual(supervisor.ensure_service_started.call_count, 4)
        self.assertEqual(
            [call.args[0] for call in supervisor.ensure_service_started.call_args_list],
            ["qdrant-shared", "mem0-memory", "filemind-api", "ai-station-context"],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
