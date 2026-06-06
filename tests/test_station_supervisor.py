from __future__ import annotations

import os
import sys
import tempfile
import unittest
from collections import OrderedDict
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from station_supervisor import (  # noqa: E402
    ServiceDefinition,
    StartAction,
    StartProvider,
    StationSupervisor,
    build_default_service_definitions,
)


def _service(
    service_id: str,
    *,
    health_url: str,
    depends_on: tuple[str, ...] = (),
    lazy: bool = False,
    failure_threshold: int = 1,
) -> ServiceDefinition:
    start_action = StartAction(command=(service_id, "start"))
    return ServiceDefinition(
        service_id=service_id,
        health_urls=(health_url,),
        depends_on=depends_on,
        start_actions=(start_action,),
        lazy=lazy,
        startup_timeout_s=2,
        liveness_interval_s=0,
        failure_threshold=failure_threshold,
    )


class StationSupervisorTests(unittest.TestCase):
    def _supervisor(
        self, services: dict[str, ServiceDefinition]
    ) -> tuple[StationSupervisor, dict[str, bool], list[str]]:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        temp_root = Path(temp_dir.name)
        supervisor = StationSupervisor(
            services=services,
            state_path=temp_root / "station_supervisor_state.json",
            log_path=temp_root / "station_supervisor.log",
        )
        probe_state: dict[str, bool] = {
            url: False for spec in services.values() for url in spec.health_urls
        }
        action_order: list[str] = []

        def fake_probe(url: str, *, timeout_seconds: int = 10) -> bool:
            return probe_state.get(url, False)

        def fake_run_action(service_id: str, action: StartAction) -> dict[str, object]:
            action_order.append(service_id)
            for url in supervisor.services[service_id].health_urls:
                probe_state[url] = True
            return {"status": "started", "command": list(action.command)}

        supervisor._probe_url = fake_probe  # type: ignore[method-assign]
        supervisor._run_action = fake_run_action  # type: ignore[method-assign]
        return supervisor, probe_state, action_order

    def test_dependency_order_places_dependencies_before_dependents(self) -> None:
        services = OrderedDict(
            [
                (
                    "ai-station-context",
                    _service(
                        "ai-station-context",
                        health_url="http://ctx",
                        depends_on=("mem0", "qdrant"),
                    ),
                ),
                (
                    "mem0",
                    _service("mem0", health_url="http://mem0", depends_on=("qdrant",)),
                ),
                ("qdrant", _service("qdrant", health_url="http://qdrant")),
            ]
        )
        supervisor, _, _ = self._supervisor(services)

        order = supervisor.dependency_order(["ai-station-context"])

        self.assertLess(order.index("qdrant"), order.index("mem0"))
        self.assertLess(order.index("mem0"), order.index("ai-station-context"))

    def test_boot_all_skips_lazy_services_and_starts_in_dependency_order(self) -> None:
        services = OrderedDict(
            [
                ("qdrant", _service("qdrant", health_url="http://qdrant")),
                (
                    "lazy-worker",
                    _service("lazy-worker", health_url="http://lazy", lazy=True),
                ),
                (
                    "ai-station-context",
                    _service(
                        "ai-station-context",
                        health_url="http://ctx",
                        depends_on=("qdrant",),
                    ),
                ),
            ]
        )
        supervisor, probe_state, action_order = self._supervisor(services)
        probe_state["http://qdrant"] = False
        probe_state["http://ctx"] = False
        probe_state["http://lazy"] = False

        payload = supervisor.boot_all()

        self.assertEqual(payload["dependency_order"], ["qdrant", "ai-station-context"])
        self.assertEqual(action_order, ["qdrant", "ai-station-context"])
        self.assertNotIn("lazy-worker", payload["snapshot"]["services"])

    def test_watch_recovers_service_once_failure_threshold_is_met(self) -> None:
        services = {
            "ai-station-context": _service(
                "ai-station-context", health_url="http://ctx", failure_threshold=2
            )
        }
        supervisor, probe_state, action_order = self._supervisor(services)
        probe_state["http://ctx"] = False
        supervisor.state["services"] = {
            "ai-station-context": {
                "failure_count": 1,
            }
        }

        payload = supervisor.watch(
            service_ids=["ai-station-context"], include_dependencies=False, once=True
        )

        self.assertEqual(action_order, ["ai-station-context"])
        self.assertEqual(payload["cycle"]["ai-station-context"]["status"], "ok")
        self.assertTrue(probe_state["http://ctx"])

    def test_slow_context_ready_probe_stays_ok_with_warning_detail(self) -> None:
        services = {
            "ai-station-context": ServiceDefinition(
                service_id="ai-station-context",
                health_urls=("http://ctx/health", "http://ctx/ready"),
                probe_timeouts={"http://ctx/ready": 30},
                slow_warning_thresholds={"http://ctx/ready": 5},
            )
        }
        supervisor, probe_state, _ = self._supervisor(services)
        probe_state["http://ctx/health"] = True
        probe_state["http://ctx/ready"] = True

        with patch(
            "station_supervisor.time.perf_counter",
            side_effect=[0.0, 0.1, 0.1, 6.4],
        ):
            payload = supervisor.status(["ai-station-context"], include_lazy=False)

        service = payload["services"]["ai-station-context"]
        ready_check = service["checks"][1]
        self.assertEqual(service["status"], "ok")
        self.assertEqual(ready_check["warning"], "slow-ready")
        self.assertEqual(ready_check["timeout_seconds"], 30)
        self.assertIn("slow-ready", ready_check["summary"])

    def test_already_healthy_service_clears_stale_failure_state(self) -> None:
        services = {
            "qdrant-shared": _service("qdrant-shared", health_url="http://qdrant")
        }
        supervisor, probe_state, action_order = self._supervisor(services)
        probe_state["http://qdrant"] = True
        lock_path = supervisor.state_path.parent / "qdrant-shared.startup.lock"
        lock_path.write_text(
            '{"pid": 999999, "service_id": "qdrant-shared", "started_at": "2026-04-22T10:00:00-04:00"}\n',
            encoding="utf-8",
        )
        supervisor.state["services"] = {
            "qdrant-shared": {
                "status": "failed",
                "failure_count": 213,
                "last_error": "Native Qdrant sidecar unavailable",
            }
        }

        with patch("station_supervisor.process_exists", return_value=False):
            payload = supervisor.ensure_service_started("qdrant-shared")

        self.assertEqual(payload["status"], "already-healthy")
        self.assertEqual(action_order, [])
        self.assertFalse(lock_path.exists())
        state = supervisor.state["services"]["qdrant-shared"]
        self.assertEqual(state["status"], "ok")
        self.assertEqual(state["failure_count"], 0)
        self.assertIsNone(state["last_error"])
        self.assertIn("last_healthy_at", state)

    def test_stale_service_start_lock_is_removed_before_starting(self) -> None:
        services = {"mem0-memory": _service("mem0-memory", health_url="http://mem0")}
        supervisor, probe_state, action_order = self._supervisor(services)
        lock_path = supervisor.state_path.parent / "mem0-memory.startup.lock"
        lock_path.write_text(
            '{"pid": 999999, "service_id": "mem0-memory", "started_at": "2026-04-22T10:00:00-04:00"}\n',
            encoding="utf-8",
        )

        with patch("station_supervisor.process_exists", return_value=False):
            payload = supervisor.ensure_service_started("mem0-memory", reason="test")

        self.assertEqual(payload["status"], "started")
        self.assertEqual(action_order, ["mem0-memory"])
        self.assertFalse(lock_path.exists())
        self.assertTrue(probe_state["http://mem0"])

    def test_noncanonical_start_is_rejected_while_session_start_owns_launch(
        self,
    ) -> None:
        services = {"mem0-memory": _service("mem0-memory", health_url="http://mem0")}
        supervisor, _, action_order = self._supervisor(services)
        lock_path = supervisor.state_path.parent / "session_start.lock"
        lock_path.write_text(
            '{"pid": 12345, "started_at": "2026-04-22T10:00:00-04:00", '
            '"command": "context_ops.py session-start --repair-stuck-lock"}\n',
            encoding="utf-8",
        )

        with patch("station_supervisor.process_exists", return_value=True):
            with self.assertRaises(RuntimeError) as context:
                supervisor.ensure_service_started("mem0-memory", reason="manual-start")

        self.assertIn("canonical AI_STATION session-start", str(context.exception))
        self.assertIn("refusing manual-start start", str(context.exception))
        self.assertEqual(action_order, [])

    def test_concurrent_service_start_waits_for_existing_owner(self) -> None:
        services = {
            "filemind-api": ServiceDefinition(
                service_id="filemind-api",
                health_urls=("http://filemind",),
                start_actions=(StartAction(command=("filemind-api", "start")),),
                startup_timeout_s=2,
                liveness_interval_s=0,
                failure_threshold=1,
                start_lock_wait_s=5,
            )
        }
        supervisor, probe_state, action_order = self._supervisor(services)
        lock_path = supervisor.state_path.parent / "filemind-api.startup.lock"
        lock_path.write_text(
            '{"pid": 12345, "service_id": "filemind-api", "started_at": "2026-04-22T10:00:00-04:00"}\n',
            encoding="utf-8",
        )

        sleep_calls = 0

        def fake_sleep(_seconds: float) -> None:
            nonlocal sleep_calls
            sleep_calls += 1
            probe_state["http://filemind"] = True

        with (
            patch("station_supervisor.process_exists", return_value=True),
            patch("station_supervisor.time.sleep", side_effect=fake_sleep),
        ):
            payload = supervisor.ensure_service_started("filemind-api", reason="test")

        self.assertEqual(payload["status"], "already-healthy")
        self.assertTrue(payload["waited_for_start_lock"])
        self.assertEqual(action_order, [])
        self.assertGreaterEqual(sleep_calls, 1)

    def test_mem0_start_actions_are_supervised_background_processes(self) -> None:
        services = build_default_service_definitions()
        mem0 = services["mem0-memory"]

        self.assertEqual(len(mem0.start_actions), 2)
        self.assertTrue(all(action.background for action in mem0.start_actions))
        self.assertTrue(all(action.pid_file for action in mem0.start_actions))
        self.assertTrue(all(action.log_path for action in mem0.start_actions))
        self.assertNotIn(
            "powershell.exe",
            {action.command[0].lower() for action in mem0.start_actions},
        )
        self.assertIn("uvicorn", mem0.start_actions[0].command)
        self.assertIn("mem0_mcp_server.py", " ".join(mem0.start_actions[1].command))

    def test_qdrant_provider_abstraction_uses_native_only_canonical_path(self) -> None:
        with patch.dict(
            os.environ,
            {
                "AI_STATION_QDRANT_SHARED_PROVIDER_ORDER": "legacy,native",
            },
        ):
            services = build_default_service_definitions()

        qdrant = services["qdrant-shared"]

        self.assertEqual(
            [provider.provider_id for provider in qdrant.start_providers],
            ["native"],
        )
        native_action = qdrant.start_providers[0].start_actions[0]
        self.assertTrue(
            native_action.command[0].endswith(
                r"projects\native_desktop\qdrant_sidecar\bin\qdrant.exe"
            )
        )
        self.assertIn(
            r"projects\native_desktop\qdrant_sidecar\config.yaml",
            " ".join(native_action.command),
        )

    def test_qdrant_native_provider_order_constructs_background_command(self) -> None:
        services = build_default_service_definitions()

        native = services["qdrant-shared"].start_providers[0]
        action = native.start_actions[0]

        self.assertEqual(native.provider_id, "native")
        self.assertEqual(native.provider_type, "native-sidecar")
        self.assertTrue(action.background)
        self.assertTrue(
            action.pid_file and action.pid_file.endswith("qdrant_native.pid")
        )
        self.assertTrue(
            action.log_path and action.log_path.endswith("qdrant_native.log")
        )
        self.assertTrue(
            action.command[0].endswith(
                r"projects\native_desktop\qdrant_sidecar\bin\qdrant.exe"
            )
        )
        self.assertIn("--config-path", action.command)
        config_argument = action.command[action.command.index("--config-path") + 1]
        self.assertTrue(config_argument.endswith("qdrant_sidecar\\config.yaml"))
        self.assertIn("--disable-telemetry", action.command)
        self.assertEqual(
            native.duplicate_listener_urls, ("http://127.0.0.1:6333/readyz",)
        )

    def test_qdrant_native_unavailable_has_no_fallback_provider(self) -> None:
        with patch.dict(
            os.environ,
            {
                "AI_STATION_QDRANT_NATIVE_EXE": r"C:\AI_STATION\projects\native_desktop\missing-qdrant.exe",
            },
        ):
            qdrant = build_default_service_definitions()["qdrant-shared"]

        supervisor, probe_state, _ = self._supervisor({"qdrant-shared": qdrant})
        executed_commands: list[list[str]] = []

        def fake_run_action(service_id: str, action: StartAction) -> dict[str, object]:
            executed_commands.append(list(action.command))
            for url in supervisor.services[service_id].health_urls:
                probe_state[url] = True
            return {"status": "started", "command": list(action.command)}

        supervisor._run_action = fake_run_action  # type: ignore[method-assign]
        with patch("station_supervisor._url_has_tcp_listener", return_value=False):
            with self.assertRaises(RuntimeError) as context:
                supervisor.ensure_service_started(
                    "qdrant-shared", include_dependencies=False, reason="test"
                )

        self.assertEqual([provider.provider_id for provider in qdrant.start_providers], ["native"])
        self.assertEqual(executed_commands, [])
        self.assertIn("missing-qdrant.exe", str(context.exception))
        self.assertIn("native qdrant executable", str(context.exception).lower())

    def test_native_provider_refuses_duplicate_listener_with_recovery_message(
        self,
    ) -> None:
        services = {
            "qdrant-shared": ServiceDefinition(
                service_id="qdrant-shared",
                health_urls=("http://127.0.0.1:6333/readyz",),
                start_providers=(
                    StartProvider(
                        provider_id="native",
                        provider_type="native-sidecar",
                        start_actions=(
                            StartAction(
                                command=("qdrant.exe", "--config-path", "config.yaml")
                            ),
                        ),
                        duplicate_listener_urls=("http://127.0.0.1:6333/readyz",),
                        recovery_message="Stop the stale native listener or restore the canonical sidecar.",
                    ),
                ),
                startup_timeout_s=1,
                liveness_interval_s=0,
                failure_threshold=1,
            )
        }
        supervisor, _, action_order = self._supervisor(services)

        with patch("station_supervisor._url_has_tcp_listener", return_value=True):
            with self.assertRaises(RuntimeError) as context:
                supervisor.ensure_service_started(
                    "qdrant-shared", include_dependencies=False, reason="test"
                )

        self.assertIn("prevents duplicate listeners", str(context.exception))
        self.assertIn(
            "Stop the stale native listener or restore the canonical sidecar",
            str(context.exception),
        )
        self.assertEqual(action_order, [])

    def test_stop_service_terminates_background_pid_and_marks_stopped(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        pid_file = Path(temp_dir.name) / "filemind_api.pid"
        pid_file.write_text("12345", encoding="utf-8")
        services = {
            "filemind-api": ServiceDefinition(
                service_id="filemind-api",
                health_urls=("http://filemind",),
                start_actions=(
                    StartAction(
                        command=("python", "-m", "filemind.api"),
                        background=True,
                        pid_file=str(pid_file),
                    ),
                ),
            )
        }
        supervisor, _, _ = self._supervisor(services)

        with (
            patch("station_supervisor.process_exists", return_value=True),
            patch("station_supervisor._terminate_process") as terminate_process,
        ):
            payload = supervisor.stop_service("filemind-api")

        terminate_process.assert_called_once_with(12345)
        self.assertEqual(payload["status"], "stopped")
        self.assertFalse(pid_file.exists())
        self.assertEqual(
            supervisor.state["services"]["filemind-api"]["status"], "stopped"
        )

    def test_restart_service_stops_then_starts_with_supervisor_path(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        pid_file = Path(temp_dir.name) / "context_mcp.pid"
        pid_file.write_text("23456", encoding="utf-8")
        services = {
            "ai-station-context": ServiceDefinition(
                service_id="ai-station-context",
                health_urls=("http://context",),
                start_actions=(
                    StartAction(
                        command=("python", "ai_station_context_mcp_server.py"),
                        background=True,
                        pid_file=str(pid_file),
                    ),
                ),
                startup_timeout_s=2,
                liveness_interval_s=0,
                failure_threshold=1,
            )
        }
        supervisor, probe_state, action_order = self._supervisor(services)
        probe_state["http://context"] = False

        with (
            patch("station_supervisor.process_exists", return_value=True),
            patch("station_supervisor._terminate_process"),
        ):
            payload = supervisor.restart_service(
                "ai-station-context", include_dependencies=False, reason="test-restart"
            )

        self.assertEqual(payload["status"], "restarted")
        self.assertEqual(payload["stop"]["status"], "stopped")
        self.assertIn(payload["start"]["status"], {"started", "already-healthy"})
        self.assertEqual(action_order, ["ai-station-context"])
        self.assertTrue(probe_state["http://context"])

    def test_repair_service_removes_invalid_lock_and_starts_service(self) -> None:
        services = {
            "qdrant-shared": _service("qdrant-shared", health_url="http://qdrant")
        }
        supervisor, probe_state, action_order = self._supervisor(services)
        lock_path = supervisor.state_path.parent / "qdrant-shared.startup.lock"
        lock_path.write_text("{not-json", encoding="utf-8")

        payload = supervisor.repair_service(
            "qdrant-shared", include_dependencies=False, reason="test-repair"
        )

        self.assertEqual(payload["status"], "repaired")
        self.assertEqual(payload["lock_repair"]["status"], "removed")
        self.assertFalse(lock_path.exists())
        self.assertEqual(action_order, ["qdrant-shared"])
        self.assertTrue(probe_state["http://qdrant"])

if __name__ == "__main__":
    unittest.main(verbosity=2)
