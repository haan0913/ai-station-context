from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import task_binding


def _write_tasks(path: Path, tasks: list[dict[str, object]]) -> None:
    path.write_text(json.dumps({"master": {"tasks": tasks}}, ensure_ascii=False), encoding="utf-8")


def _copy_json(payload: dict[str, object]) -> dict[str, object]:
    return json.loads(json.dumps(payload))


def _init_git_root(root: Path) -> None:
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True, text=True)


def _context_package_evidence_fixture(root: Path) -> tuple[Path, Path, dict[str, object]]:
    _init_git_root(root)
    tasks_json = root / "tasks.json"
    active_task_file = root / ".ai_station" / "active_task.txt"
    active_task_file.parent.mkdir()
    active_task_file.write_text("42", encoding="utf-8")
    _write_tasks(
        tasks_json,
        [
            {
                "id": "42",
                "title": "Direct evidence package task",
                "description": "Verify package evidence.",
                "status": "in-progress",
                "priority": "high",
                "dependencies": [],
                "updatedAt": "2026-05-18T00:00:00.000Z",
            }
        ],
    )
    (root / "dirty.txt").write_text("dirty", encoding="utf-8")
    evidence = task_binding.build_context_package_evidence(
        root=root,
        tasks_json=tasks_json,
        active_task_file=active_task_file,
        task_ref="42",
    )
    return tasks_json, active_task_file, evidence


class TaskBindingFastPathTests(unittest.TestCase):
    def test_normalize_task_id_strips_utf8_bom_and_rejects_zero(self) -> None:
        self.assertEqual(task_binding.normalize_task_id("\ufeff49"), 49)
        self.assertIsNone(task_binding.normalize_task_id("0"))

    def test_default_task_id_reads_bom_prefixed_active_task_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            active_task_file = Path(tmp) / "active_task.txt"
            active_task_file.write_text("\ufeff49\n", encoding="utf-8")
            with patch.object(task_binding, "ACTIVE_TASK_FILE", active_task_file):
                self.assertEqual(task_binding.default_task_id(), 49)

    def test_select_next_task_resumes_in_progress_before_pending(self) -> None:
        tasks = [
            {"id": "1", "title": "Blocked high", "status": "pending", "priority": "high", "dependencies": ["99"]},
            {"id": "2", "title": "Ready medium", "status": "pending", "priority": "medium", "dependencies": []},
            {"id": "3", "title": "Resume current", "status": "in-progress", "priority": "low", "dependencies": []},
        ]

        selected, diagnostics = task_binding.select_next_task(tasks)

        self.assertIsNotNone(selected)
        self.assertEqual(selected["id"], "3")
        self.assertEqual(diagnostics["ready_candidates"], 2)
        self.assertEqual(diagnostics["blocked_candidates"], 1)
        self.assertEqual(diagnostics["invalid_dependency_refs"], 1)

    def test_select_next_task_respects_done_dependencies_then_priority(self) -> None:
        tasks = [
            {"id": "1", "title": "Foundation", "status": "done", "priority": "high", "dependencies": []},
            {"id": "2", "title": "Ready high", "status": "pending", "priority": "high", "dependencies": ["1"]},
            {"id": "3", "title": "Ready medium", "status": "pending", "priority": "medium", "dependencies": []},
        ]

        selected, diagnostics = task_binding.select_next_task(tasks)

        self.assertIsNotNone(selected)
        self.assertEqual(selected["id"], "2")
        self.assertEqual(diagnostics["ready_candidates"], 2)
        self.assertEqual(diagnostics["blocked_candidates"], 0)

    def test_build_next_task_brief_omits_full_context_and_caps_task_text(self) -> None:
        long_details = " ".join(["token-heavy details"] * 80)
        tasks = [
            {
                "id": "70",
                "title": "Optimize fresh-session next-task retrieval token budget",
                "description": "Reduce fresh-session queue lookup overhead.",
                "details": long_details,
                "testStrategy": "Run the compact task-brief tests.",
                "status": "pending",
                "priority": "high",
                "dependencies": [],
                "metadata": {
                    "atlas_policy": {
                        "scope": {"allowed_files": ["projects/source/ai_station_context/task_binding.py"]},
                        "acceptance": {"commands": ["python -m unittest"]},
                    }
                },
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tasks_json = Path(tmp) / "tasks.json"
            _write_tasks(tasks_json, tasks)

            brief = task_binding.build_next_task_brief(tasks_json=tasks_json, max_text_chars=64)

        self.assertEqual(brief["schema_version"], task_binding.NEXT_TASK_BRIEF_SCHEMA_VERSION)
        self.assertEqual(brief["task"]["id"], "70")
        self.assertLessEqual(len(brief["task"]["details"]), 64)
        self.assertTrue(brief["task"]["details"].endswith("…"))
        self.assertIn("atlas_policy", brief["task"])

    def test_build_task_packet_for_exact_subtask_omits_parent_bodies(self) -> None:
        parent_details = "parent body " * 80
        tasks = [
            {
                "id": "156",
                "title": "Bookmark cluster deep research and validation pass v1",
                "description": "Parent description should not be dumped",
                "details": parent_details,
                "status": "in-progress",
                "priority": "high",
                "dependencies": [],
                "metadata": {
                    "atlas_policy": {
                        "scope": {
                            "allowed_files": ["hub/docs/research/cluster_research/"],
                            "forbidden_paths": ["projects/source/mem0/"],
                        }
                    }
                },
                "subtasks": [
                    {
                        "id": "11",
                        "title": "Research RC-0011",
                        "description": "Exact subtask description",
                        "status": "pending",
                        "dependencies": [],
                    }
                ],
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks_json = root / "tasks.json"
            _write_tasks(tasks_json, tasks)

            packet = task_binding.build_task_packet(
                "156.11",
                root=root,
                tasks_json=tasks_json,
                include_git=False,
            )

        self.assertEqual(packet["schema_version"], task_binding.TASK_PACKET_SCHEMA_VERSION)
        self.assertEqual(packet["task_id"], "156.11")
        self.assertEqual(packet["parent"]["id"], "156")
        self.assertNotIn("details", packet["parent"])
        self.assertNotIn("subtasks", packet["parent"])
        self.assertEqual(packet["task"]["title"], "Research RC-0011")
        self.assertTrue(packet["output_caps"]["parent_task_bodies_omitted"])

    @unittest.skipIf(shutil.which("git") is None, "git is required for direct evidence validation")
    def test_context_package_evidence_records_direct_sources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks_json, active_task_file, evidence = _context_package_evidence_fixture(root)

        self.assertEqual(evidence["schema_version"], task_binding.DIRECT_EVIDENCE_SCHEMA_VERSION)
        self.assertEqual(Path(str(evidence["selected_repo_root"])).resolve(), root.resolve())
        self.assertEqual(evidence["active_task_marker"]["task_ref"], "42")
        self.assertEqual(evidence["task_binding"]["task_ref"], "42")
        self.assertEqual(evidence["task_packet_source"]["task"]["updatedAt"], "2026-05-18T00:00:00.000Z")
        self.assertEqual(evidence["task_packet_source"]["tasks_json"]["path"], str(tasks_json))
        self.assertEqual(evidence["active_task_marker"]["path"], str(active_task_file))
        self.assertGreaterEqual(evidence["git"]["dirty_count"], 1)
        source_kinds = {item["kind"] for item in evidence["evidence_sources"]}
        self.assertEqual(source_kinds, {"active_task_marker", "taskmaster_tasks_json", "git_status"})
        contract = evidence["direct_mode_contract"]
        self.assertFalse(contract["context_package_required_for_ordinary_startup"])
        self.assertFalse(contract["get_context_package_required_for_ordinary_startup"])
        self.assertFalse(contract["ai_station_context_readiness_required_for_ordinary_startup"])
        self.assertFalse(contract["filemind_readiness_required_for_ordinary_startup"])
        self.assertFalse(contract["bookmark_semantic_retrieval_required_for_ordinary_startup"])
        self.assertFalse(contract["semantic_retrieval_required_for_ordinary_startup"])
        self.assertFalse(contract["extended_stack_health_required_for_ordinary_startup"])
        self.assertEqual(
            contract["ordinary_startup_fallback"],
            "filesystem_git_taskmaster_core_health_direct_evidence",
        )

    @unittest.skipIf(shutil.which("git") is None, "git is required for direct evidence validation")
    def test_validate_context_package_direct_evidence_accepts_fresh_match(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks_json, active_task_file, evidence = _context_package_evidence_fixture(root)

            validation = task_binding.validate_context_package_direct_evidence(
                evidence,
                root=root,
                tasks_json=tasks_json,
                active_task_file=active_task_file,
                expected_task_ref="42",
            )

        self.assertEqual(validation["status"], "ok")
        self.assertEqual(validation["errors"], [])

    @unittest.skipIf(shutil.which("git") is None, "git is required for direct evidence validation")
    def test_validate_context_package_direct_evidence_rejects_stale_package(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks_json, active_task_file, evidence = _context_package_evidence_fixture(root)
            stale = _copy_json(evidence)
            stale["created_at_epoch"] = 0
            stale["created_at_utc"] = "1970-01-01T00:00:00Z"

            validation = task_binding.validate_context_package_direct_evidence(
                stale,
                root=root,
                tasks_json=tasks_json,
                active_task_file=active_task_file,
                expected_task_ref="42",
                max_age_seconds=1,
            )

        self.assertEqual(validation["status"], "failed")
        self.assertIn("stale_package_state", {error["error"] for error in validation["errors"]})

    @unittest.skipIf(shutil.which("git") is None, "git is required for direct evidence validation")
    def test_validate_context_package_direct_evidence_rejects_wrong_repo_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks_json, active_task_file, evidence = _context_package_evidence_fixture(root)
            wrong_root = _copy_json(evidence)
            wrong_root["selected_repo_root"] = str(root / "other")

            validation = task_binding.validate_context_package_direct_evidence(
                wrong_root,
                root=root,
                tasks_json=tasks_json,
                active_task_file=active_task_file,
                expected_task_ref="42",
            )

        self.assertEqual(validation["status"], "failed")
        self.assertIn("selected_repo_root", {error["field"] for error in validation["errors"]})

    @unittest.skipIf(shutil.which("git") is None, "git is required for direct evidence validation")
    def test_validate_context_package_direct_evidence_rejects_wrong_task_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks_json, active_task_file, evidence = _context_package_evidence_fixture(root)
            wrong_task = _copy_json(evidence)
            wrong_task["active_task_marker"]["task_ref"] = "99"
            wrong_task["task_binding"]["task_ref"] = "99"

            validation = task_binding.validate_context_package_direct_evidence(
                wrong_task,
                root=root,
                tasks_json=tasks_json,
                active_task_file=active_task_file,
                expected_task_ref="42",
            )

        self.assertEqual(validation["status"], "failed")
        self.assertIn("wrong_task_id", {error["error"] for error in validation["errors"]})

    @unittest.skipIf(shutil.which("git") is None, "git is required for direct evidence validation")
    def test_validate_context_package_direct_evidence_rejects_dirty_state_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks_json, active_task_file, evidence = _context_package_evidence_fixture(root)
            dirty_mismatch = _copy_json(evidence)
            dirty_mismatch["git"]["dirty_count"] = int(dirty_mismatch["git"]["dirty_count"]) + 1

            validation = task_binding.validate_context_package_direct_evidence(
                dirty_mismatch,
                root=root,
                tasks_json=tasks_json,
                active_task_file=active_task_file,
                expected_task_ref="42",
            )

        self.assertEqual(validation["status"], "failed")
        self.assertIn("mismatched_git_claim", {error["error"] for error in validation["errors"]})


if __name__ == "__main__":
    unittest.main(verbosity=2)
