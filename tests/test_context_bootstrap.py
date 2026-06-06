from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import context_service  # noqa: E402


def _sample_readiness() -> dict[str, object]:
    return {
        "status": "degraded",
        "operations": {"status": {"mode": "operator"}},
        "mem0-memory": {
            "status": "ok",
            "policy": {
                "write_mode": "durable_first",
                "min_confidence": 0.8,
                "allowed_categories": ["project_decision", "workflow_rule", "tooling_fact"],
            },
        },
        "filemind-main": {"status": "failed"},
        "bookmark-library": {"status": "degraded"},
    }


def _healthy_readiness() -> dict[str, object]:
    return {
        "status": "ok",
        "runtime": {},
        "service_snapshot": {"service_snapshot_version": "snapshot.test"},
        "operations": {
            "status": {
                "mode": "windows-service",
                "http": {
                    "probed": True,
                    "health_ok": True,
                    "ready_ok": True,
                },
            }
        },
        "mem0-memory": {"status": "ok"},
        "filemind-main": {"status": "ok"},
        "bookmark-library": {"status": "ok"},
        "dependency_statuses": {
            "qdrant-shared": {"status": "ok"},
            "filemind-api": {"status": "ok"},
        },
    }


def _sample_direct_evidence() -> dict[str, object]:
    return {
        "schema_version": "evidence.test",
        "created_at_utc": "2026-05-18T00:00:00Z",
        "selected_repo_root": "C:/AI_STATION",
        "direct_mode_contract": {
            "ordinary_startup_default": "Direct Mode",
            "context_package_required_for_ordinary_startup": False,
        },
    }


class ContextBootstrapTests(unittest.TestCase):
    def test_readiness_summary_tracks_degraded_authorities(self) -> None:
        service = context_service.ContextService()

        summary = service._readiness_summary(_sample_readiness())

        self.assertEqual(summary["overall_status"], "degraded")
        self.assertEqual(summary["degraded_authorities"], ["filemind-main", "bookmark-library"])
        self.assertTrue(summary["multiple_systems_degraded"])
        self.assertEqual(summary["memory_write_mode"], "durable_first")
        self.assertEqual(summary["memory_min_confidence"], 0.8)

    def test_readiness_summary_tracks_dependency_statuses_and_probe_metadata(self) -> None:
        service = context_service.ContextService()
        readiness = _sample_readiness()
        readiness["dependency_statuses"] = {
            "qdrant-shared": {"status": "degraded"},
            "filemind-api": {"status": "ok"},
        }
        readiness["probe_context"] = {"source": "cache", "age_seconds": 12.5}

        summary = service._readiness_summary(readiness)

        self.assertEqual(summary["dependency_statuses"]["qdrant-shared"], "degraded")
        self.assertEqual(summary["degraded_dependencies"], ["qdrant-shared"])
        self.assertEqual(summary["probe_source"], "cache")
        self.assertEqual(summary["probe_age_seconds"], 12.5)
        self.assertTrue(summary["multiple_systems_degraded"])

    def test_build_context_package_codex_profile_includes_bootstrap_and_branding(self) -> None:
        service = context_service.ContextService()
        readiness = _sample_readiness()

        with patch.object(service, "get_readiness", return_value=readiness), patch.object(
            service,
            "list_datasets",
            return_value={"manifest_version": "manifest.test", "datasets": []},
        ), patch.object(
            context_service,
            "build_service_snapshot",
            return_value={"service_snapshot_version": "snapshot.test"},
        ), patch.object(
            context_service,
            "validate_plan_alignment",
            return_value={"contract_version": "plan.test", "status": "ok", "summary": {}},
        ), patch.object(
            context_service,
            "default_task_id",
            return_value=None,
        ), patch.object(
            context_service,
            "build_skill_router_advisory",
            return_value={"status": "idle", "mode": "advisory"},
        ), patch.object(
            context_service,
            "build_context_package_evidence",
            return_value=_sample_direct_evidence(),
        ), patch.object(
            context_service,
            "validate_context_package_direct_evidence",
            return_value={"schema_version": "evidence.test", "status": "ok", "errors": []},
        ):
            package = service.build_context_package(agent_id="codex", profile="codex")

        self.assertEqual(package["profile"], "codex")
        self.assertEqual(package["requested_profile"], "codex")
        self.assertEqual(package["active_mcp_servers"], ["ai-station-context", "mem0-memory"])
        self.assertIn("context_lanes", package)
        context_lane_ids = [lane["lane_id"] for lane in package["context_lanes"]["lanes"]]
        self.assertIn("obsidian-qmd", context_lane_ids)
        self.assertIn("notebooklm", context_lane_ids)
        self.assertEqual(package["atlas_forge"]["umbrella_name"], "Atlas Forge")
        self.assertTrue(package["atlas_forge"]["branding_only"])
        self.assertEqual(package["direct_evidence"]["selected_repo_root"], "C:/AI_STATION")
        self.assertEqual(package["direct_evidence_validation"]["status"], "ok")
        self.assertFalse(
            package["direct_evidence"]["direct_mode_contract"]["context_package_required_for_ordinary_startup"]
        )
        self.assertEqual(package["bootstrap"]["mode"], "prompt_mcp_preflight")
        self.assertTrue(
            any("Direct Mode" in item and "ordinary startup default" in item for item in package["bootstrap"]["preflight_checklist"])
        )
        self.assertFalse(
            any(item.startswith("Load get_context_package") for item in package["bootstrap"]["preflight_checklist"])
        )
        self.assertIn("context_lanes", package["bootstrap"]["routing_rules"])
        self.assertEqual(package["bootstrap"]["native_codex_sessionstart"]["status"], "unverified")
        self.assertEqual(
            [layer["name"] for layer in package["bootstrap"]["architecture_layers"]],
            ["weights", "context", "harness", "infrastructure"],
        )
        self.assertEqual(
            package["bootstrap"]["prompt_blocks"],
            [
                "dependency_checks",
                "tool_persistence_rules",
                "verification_loop",
                "citation_rules",
                "completeness_contract",
            ],
        )
        self.assertEqual(
            package["bootstrap"]["degraded_mode"]["memory"]["buffer_path"],
            str(context_service.ATLAS_FORGE_QUEUE_PATH),
        )
        self.assertEqual(
            package["bootstrap"]["tool_execution_policy"]["serialize"],
            [
                "file_edits",
                "writes",
                "mutating_shell_commands",
                "destructive_operations",
                "manual_patch_application",
            ],
        )

    def test_unknown_profile_falls_back_to_base_but_keeps_request(self) -> None:
        service = context_service.ContextService()
        readiness = _sample_readiness()

        with patch.object(service, "get_readiness", return_value=readiness), patch.object(
            service,
            "list_datasets",
            return_value={"manifest_version": "manifest.test", "datasets": []},
        ), patch.object(
            context_service,
            "build_service_snapshot",
            return_value={"service_snapshot_version": "snapshot.test"},
        ), patch.object(
            context_service,
            "validate_plan_alignment",
            return_value={"contract_version": "plan.test", "status": "ok", "summary": {}},
        ), patch.object(
            context_service,
            "default_task_id",
            return_value=None,
        ), patch.object(
            context_service,
            "build_skill_router_advisory",
            return_value={"status": "idle", "mode": "advisory"},
        ), patch.object(
            context_service,
            "build_context_package_evidence",
            return_value=_sample_direct_evidence(),
        ), patch.object(
            context_service,
            "validate_context_package_direct_evidence",
            return_value={"schema_version": "evidence.test", "status": "ok", "errors": []},
        ):
            package = service.build_context_package(agent_id="codex", profile="unknown-profile")

        self.assertEqual(package["profile"], "base")
        self.assertEqual(package["requested_profile"], "unknown-profile")
        self.assertEqual(package["active_mcp_servers"], ["ai-station-context", "mem0-memory"])

    def test_bootstrap_surfaces_self_hosting_roots_and_multi_system_degradation(self) -> None:
        service = context_service.ContextService()
        readiness = _sample_readiness()

        bootstrap = service._build_codex_bootstrap(
            readiness=readiness,
            authority=service.documents["authority_policy"],
            routing=service.documents["routing_policy"],
        )

        self.assertEqual(
            bootstrap["degraded_mode"]["multi_system"]["degraded_authorities"],
            ["filemind-main", "bookmark-library"],
        )
        self.assertEqual(
            bootstrap["self_hosting_awareness"]["subsystems"]["mem0-memory"]["roots"],
            [str(context_service.AI_STATION_ROOT / "projects" / "source" / "mem0")],
        )
        self.assertEqual(
            bootstrap["distillation"]["bootstrap_note_path"],
            str(context_service.ATLAS_FORGE_BOOTSTRAP_NOTE_PATH),
        )
        self.assertEqual(
            bootstrap["instruction_hierarchy"][-1]["source"],
            str(context_service.ATLAS_FORGE_RULES_PATH),
        )

    def test_build_context_package_binds_task_and_skill_router_advisory(self) -> None:
        service = context_service.ContextService()
        readiness = _sample_readiness()
        task = {
            "id": 87,
            "title": "Wire skill router into agent startup as advisory rollout",
            "details": "large task body " * 100,
            "subtasks": [{"id": 1, "title": "child"}],
            "metadata": {
                "atlas_policy": {
                    "scope": {
                        "allowed_files": ["projects/source/ai_station_context/context_service.py"],
                        "forbidden_paths": ["projects/source/mem0/"],
                    }
                }
            },
        }
        advisory = {
            "status": "ok",
            "mode": "advisory",
            "advisory_only": True,
            "selected": [{"name": "skill-creator", "matched_terms": ["skill"]}],
            "rejected": [{"name": "PowerPoint", "reason": "no_trigger_match"}],
        }

        with patch.object(service, "get_readiness", return_value=readiness), patch.object(
            service,
            "list_datasets",
            return_value={"manifest_version": "manifest.test", "datasets": []},
        ), patch.object(
            context_service,
            "build_service_snapshot",
            return_value={"service_snapshot_version": "snapshot.test"},
        ), patch.object(
            context_service,
            "validate_plan_alignment",
            return_value={"contract_version": "plan.test", "status": "ok", "summary": {}},
        ), patch.object(
            context_service,
            "load_task",
            return_value=task,
        ), patch.object(
            context_service,
            "build_skill_router_advisory",
            return_value=advisory,
        ), patch.object(
            context_service,
            "build_context_package_evidence",
            return_value=_sample_direct_evidence(),
        ), patch.object(
            context_service,
            "validate_context_package_direct_evidence",
            return_value={"schema_version": "evidence.test", "status": "ok", "errors": []},
        ):
            package = service.build_context_package(agent_id="codex", profile="codex", task_id=87)

        self.assertEqual(package["task"]["id"], 87)
        self.assertNotIn("subtasks", package["task"])
        self.assertLessEqual(len(package["task"]["details"]), 700)
        self.assertEqual(package["task_binding"]["mode"], "compact")
        self.assertTrue(package["task_binding"]["full_task_omitted"])
        self.assertEqual(
            package["atlas_policy"]["scope"]["allowed_files"],
            ["projects/source/ai_station_context/context_service.py"],
        )
        self.assertEqual(package["skill_router_advisory"], advisory)

    def test_build_context_package_can_include_full_task_when_requested(self) -> None:
        service = context_service.ContextService()
        readiness = _sample_readiness()
        task = {
            "id": 88,
            "title": "Debug full task payload",
            "details": "body",
            "subtasks": [{"id": 1, "title": "child"}],
        }
        with patch.object(service, "get_readiness", return_value=readiness), patch.object(
            service,
            "list_datasets",
            return_value={"manifest_version": "manifest.test", "datasets": []},
        ), patch.object(
            context_service,
            "build_service_snapshot",
            return_value={"service_snapshot_version": "snapshot.test"},
        ), patch.object(
            context_service,
            "validate_plan_alignment",
            return_value={"contract_version": "plan.test", "status": "ok", "summary": {}},
        ), patch.object(
            context_service,
            "load_task",
            return_value=task,
        ), patch.object(
            context_service,
            "build_skill_router_advisory",
            return_value={"status": "idle", "mode": "advisory"},
        ), patch.object(
            context_service,
            "build_context_package_evidence",
            return_value=_sample_direct_evidence(),
        ), patch.object(
            context_service,
            "validate_context_package_direct_evidence",
            return_value={"schema_version": "evidence.test", "status": "ok", "errors": []},
        ):
            package = service.build_context_package(
                agent_id="codex",
                profile="codex",
                task_id=88,
                include_full_task=True,
            )

        self.assertIn("subtasks", package["task"])
        self.assertEqual(package["task_binding"]["mode"], "full")

    def test_get_readiness_marks_dependency_probe_failures_as_degraded(self) -> None:
        service = context_service.ContextService()

        with patch.object(
            context_service,
            "get_mem0_status",
            return_value={"status": "ok", "policy": {"write_mode": "durable_first", "min_confidence": 0.8}},
        ), patch.object(
            context_service,
            "get_filemind_status",
            return_value={"status": "ok"},
        ), patch.object(
            context_service,
            "get_bookmark_status",
            return_value={"status": "ok"},
        ), patch.object(
            context_service,
            "get_runtime_status",
            return_value={},
        ), patch.object(
            context_service,
            "get_backup_settings",
            return_value={},
        ), patch.object(
            context_service,
            "query_operator_status",
            return_value={"mode": "windows-service"},
        ), patch.object(
            context_service,
            "build_service_snapshot",
            return_value={
                "service_snapshot_version": "snapshot.test",
                "services": {
                    "qdrant-shared": {"health_url": "http://qdrant/readyz", "transport": "http", "profile": "internal"},
                    "filemind-api": {"health_url": "http://filemind/api/health", "transport": "http", "profile": "internal"},
                },
            },
        ), patch.object(
            context_service,
            "test_http_endpoint",
            side_effect=lambda url: "filemind" in url,
        ):
            readiness = service.get_readiness(force_refresh=True)

        self.assertEqual(readiness["status"], "degraded")
        self.assertEqual(readiness["dependency_statuses"]["qdrant-shared"]["status"], "degraded")
        self.assertEqual(readiness["dependency_statuses"]["filemind-api"]["status"], "ok")
        self.assertEqual(readiness["probe_context"]["source"], "live")

    def test_get_ready_summary_prefers_live_readiness_over_cached_green_status(self) -> None:
        service = context_service.ContextService()
        cached_package = {
            "_cache_path": "C:/cache/context_package.codex.interactive.json",
            "_cache_age_seconds": 42.0,
            "readiness": {"status": "ok"},
            "datasets": {"datasets": [{"dataset_id": "bookmark-library", "status": {"status": "ok"}}]},
            "plan_alignment": {"contract_version": "plan.test", "status": "ok", "summary": {}},
            "profile": "codex",
            "manifest_version": "manifest.cached",
            "policy_version": "policy.cached",
            "service_snapshot_version": "snapshot.cached",
        }
        cache_status = {
            "status": "fresh",
            "source": cached_package["_cache_path"],
            "age_seconds": cached_package["_cache_age_seconds"],
            "max_age_seconds": service.READY_PACKAGE_MAX_AGE_SECONDS,
            "used_for_status": False,
            "_package": cached_package,
        }
        live_readiness = {
            "status": "degraded",
            "runtime": {},
            "operations": {},
            "service_snapshot": {"service_snapshot_version": "snapshot.live"},
            "mem0-memory": {"status": "ok"},
            "filemind-main": {"status": "ok"},
            "bookmark-library": {"status": "degraded"},
            "dependency_statuses": {},
        }

        with patch.object(service, "_latest_context_package_cache_status", return_value=cache_status), patch.object(
            service,
            "get_readiness",
            return_value=live_readiness,
        ), patch.object(
            context_service,
            "validate_plan_alignment",
            return_value={"contract_version": "plan.test", "status": "ok", "summary": {}},
        ):
            payload = service.get_ready_summary()

        self.assertEqual(payload["status"], "degraded")
        self.assertEqual(payload["dataset_statuses"]["bookmark-library"], "degraded")
        self.assertEqual(payload["cache"]["status"], "fresh")
        self.assertFalse(payload["cache"]["used_for_status"])

    def test_get_ready_summary_names_degraded_services_and_direct_mode_fallback(self) -> None:
        service = context_service.ContextService()
        live_readiness = {
            "status": "degraded",
            "runtime": {},
            "service_snapshot": {"service_snapshot_version": "snapshot.test"},
            "operations": {
                "status": {
                    "mode": "stopped",
                    "http": {
                        "probed": True,
                        "health_ok": False,
                        "ready_ok": False,
                    },
                }
            },
            "mem0-memory": {"status": "ok"},
            "filemind-main": {"status": "failed", "error": "backend missing"},
            "bookmark-library": {"status": "degraded", "error": "semantic store unavailable"},
            "dependency_statuses": {
                "qdrant-shared": {"status": "degraded", "error": "Service registry entry is missing."},
                "filemind-api": {"status": "degraded", "error": "Live probe failed for http://filemind/api/health"},
            },
        }
        cache_status = {
            "status": "missing",
            "source": None,
            "age_seconds": None,
            "max_age_seconds": service.READY_PACKAGE_MAX_AGE_SECONDS,
            "used_for_status": False,
        }

        with patch.object(service, "_latest_context_package_cache_status", return_value=cache_status), patch.object(
            service,
            "get_readiness",
            return_value=live_readiness,
        ), patch.object(
            context_service,
            "validate_plan_alignment",
            return_value={"contract_version": "plan.test", "status": "ok", "summary": {}},
        ):
            payload = service.get_ready_summary()

        diagnostics = payload["diagnostics"]
        self.assertEqual(payload["status"], "degraded")
        self.assertEqual(diagnostics["context_layer_use"], "explicit-use-or-diagnostic")
        self.assertFalse(diagnostics["required_for_ordinary_startup"])
        self.assertFalse(any(diagnostics["ordinary_startup_requires"].values()))
        self.assertIn("ai-station-context", diagnostics["degraded_service_names"])
        self.assertIn("filemind-main", diagnostics["degraded_service_names"])
        self.assertIn("bookmark-library", diagnostics["degraded_service_names"])
        self.assertIn("qdrant-shared", diagnostics["degraded_service_names"])
        self.assertIn("filemind-api", diagnostics["degraded_service_names"])
        self.assertTrue(diagnostics["acceptance_states"]["service_down"])
        self.assertTrue(diagnostics["acceptance_states"]["missing_backend"])
        self.assertEqual(diagnostics["direct_mode_fallback"]["status"], "available")
        self.assertTrue(any("Task Master packet" in step for step in diagnostics["direct_mode_fallback"]["steps"]))

    def test_get_ready_summary_reports_slow_ready_without_direct_mode_blocker(self) -> None:
        service = context_service.ContextService()
        live_readiness = _healthy_readiness()
        live_readiness["status"] = "degraded"
        live_readiness["operations"] = {
            "status": {
                "mode": "http-only",
                "http": {
                    "probed": True,
                    "health_ok": True,
                    "ready_ok": False,
                },
            }
        }
        cache_status = {
            "status": "missing",
            "source": None,
            "age_seconds": None,
            "max_age_seconds": service.READY_PACKAGE_MAX_AGE_SECONDS,
            "used_for_status": False,
        }

        with patch.object(service, "_latest_context_package_cache_status", return_value=cache_status), patch.object(
            service,
            "get_readiness",
            return_value=live_readiness,
        ), patch.object(
            context_service,
            "validate_plan_alignment",
            return_value={"contract_version": "plan.test", "status": "ok", "summary": {}},
        ):
            payload = service.get_ready_summary()

        diagnostics = payload["diagnostics"]
        self.assertEqual(payload["status"], "degraded")
        self.assertIn("ai-station-context", diagnostics["degraded_service_names"])
        self.assertFalse(diagnostics["acceptance_states"]["service_down"])
        self.assertTrue(diagnostics["acceptance_states"]["slow_ready"])
        self.assertFalse(diagnostics["ordinary_startup_requires"]["ai_station_context_readiness"])
        self.assertFalse(diagnostics["ordinary_startup_requires"]["extended_stack_health"])

    def test_get_ready_summary_reports_stale_cache_without_using_it_for_status(self) -> None:
        service = context_service.ContextService()
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            cache_path = cache_dir / "context_package.codex.interactive.json"
            cache_path.write_text(json.dumps({"readiness": {"status": "ok"}}), encoding="utf-8")
            stale_mtime = context_service.time() - service.READY_PACKAGE_MAX_AGE_SECONDS - 60
            os.utime(cache_path, (stale_mtime, stale_mtime))

            with patch.object(context_service, "CONTEXT_CACHE_DIR", cache_dir), patch.object(
                service,
                "get_readiness",
                return_value=_healthy_readiness(),
            ), patch.object(
                context_service,
                "validate_plan_alignment",
                return_value={"contract_version": "plan.test", "status": "ok", "summary": {}},
            ):
                payload = service.get_ready_summary()

        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["cache"]["status"], "stale")
        self.assertFalse(payload["cache"]["used_for_status"])
        self.assertTrue(payload["diagnostics"]["acceptance_states"]["stale_cache_package"])
        self.assertIn("context-package-cache", payload["diagnostics"]["degraded_service_names"])

    def test_build_next_task_brief_does_not_query_readiness(self) -> None:
        service = context_service.ContextService()
        tasks_payload = {
            "master": {
                "tasks": [
                    {
                        "id": "70",
                        "title": "Optimize fresh-session next-task retrieval token budget",
                        "description": "Return the next task without full startup context.",
                        "status": "pending",
                        "priority": "high",
                        "dependencies": [],
                    }
                ]
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            tasks_json = Path(tmp) / "tasks.json"
            tasks_json.write_text(json.dumps(tasks_payload), encoding="utf-8")
            with patch.object(
                service,
                "get_readiness",
                side_effect=AssertionError("readiness fan-out forbidden"),
            ), patch.object(
                context_service,
                "default_task_id",
                return_value=None,
            ):
                brief = service.build_next_task_brief(tasks_json=tasks_json)

        self.assertEqual(brief["task"]["id"], "70")
        self.assertIn("readiness", brief["budget"]["omits"])

    def test_recall_memory_applies_service_level_output_cap(self) -> None:
        service = context_service.ContextService()
        long_snippet = "x" * 700
        with patch.object(
            context_service,
            "search_mem0",
            return_value=[{"snippet": long_snippet, "metadata": {}}],
        ):
            payload = service.recall_memory("context budget", limit=50)

        self.assertEqual(payload["output_caps"]["effective_limit"], context_service.SERVICE_OUTPUT_CAPS["memory_results"])
        self.assertLessEqual(len(payload["results"][0]["snippet"]), context_service.SERVICE_OUTPUT_CAPS["result_snippet_chars"])
        self.assertTrue(payload["results"][0]["metadata"]["snippet_truncated_by_context_service"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
