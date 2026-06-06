from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import skill_router_advisory


class SkillRouterAdvisoryTests(unittest.TestCase):
    def test_build_skill_router_advisory_uses_task_prompt_and_stays_advisory(self) -> None:
        routed = {
            "policy_version": "2026-04-21.skill-router.v1",
            "skill_count": 3,
            "route": {
                "budget": {"selected_count": 1},
                "escalation": {"required": False},
                "selected": [
                    {
                        "name": "Excel",
                        "score": 6,
                        "matched_terms": ["spreadsheet", "xlsx"],
                        "reasons": ["trigger terms matched: spreadsheet, xlsx"],
                    }
                ],
                "not_selected": [
                    {"name": "PowerPoint", "reason": "no_trigger_match", "score": 0},
                    {
                        "name": "openai-docs",
                        "reason": "implicit_activation_disabled",
                        "score": 4,
                        "matched_terms": ["official documentation"],
                    },
                ],
            },
        }
        task = {
            "id": 87,
            "title": "Analyze spreadsheet exports",
            "description": "Need an xlsx workbook and chart",
        }

        with patch.object(skill_router_advisory, "_route_prompt", return_value=routed):
            advisory = skill_router_advisory.build_skill_router_advisory(task=task)

        self.assertEqual(advisory["status"], "ok")
        self.assertTrue(advisory["advisory_only"])
        self.assertEqual(advisory["task"]["id"], 87)
        self.assertEqual(advisory["selected"][0]["name"], "Excel")
        self.assertEqual(advisory["rejected"][0]["name"], "openai-docs")
        self.assertIn("config_toggles", advisory["reload_requirements"])

    def test_format_skill_router_advisory_summary_mentions_override_and_refresh(self) -> None:
        summary = skill_router_advisory.format_skill_router_advisory_summary(
            {
                "status": "ok",
                "selected": [{"name": "Excel", "matched_terms": ["spreadsheet"], "reasons": []}],
                "rejected": [{"name": "PowerPoint", "reason": "no_trigger_match"}],
            }
        )

        self.assertIn("selected=Excel[spreadsheet]", summary)
        self.assertIn("rejected=PowerPoint[no_trigger_match]", summary)
        self.assertIn("explicit override allowed", summary)
        self.assertIn("restart only if skill or config changes do not appear", summary)

    def test_startup_preview_hides_low_signal_suppressed_matches(self) -> None:
        routed = {
            "policy_version": "2026-04-21.skill-router.v1",
            "skill_count": 3,
            "route": {
                "budget": {"selected_count": 1},
                "escalation": {"required": False},
                "selected": [
                    {
                        "name": "openclaude-bypass",
                        "score": 4,
                        "matched_terms": ["prompts", "task"],
                        "reasons": ["trigger terms matched: prompts, task"],
                    }
                ],
                "not_selected": [
                    {
                        "name": "distill-experience-trace",
                        "reason": "quarantined_candidate",
                        "score": 2,
                        "matched_terms": ["task"],
                    },
                    {"name": "PowerPoint", "reason": "no_trigger_match", "score": 0},
                ],
            },
        }
        task = {
            "id": 100,
            "title": "Tune startup advisory routing",
            "description": (
                "Keep startup advisory output clean when low-confidence prompt "
                "or task terms match irrelevant skills."
            ),
        }

        with patch.object(skill_router_advisory, "_route_prompt", return_value=routed):
            advisory = skill_router_advisory.build_skill_router_advisory(task=task)

        self.assertEqual(advisory["selected"], [])
        self.assertEqual(advisory["rejected"], [])
        self.assertEqual(
            advisory["selection_summary"]["suppressed_low_confidence_count"], 1
        )
        summary = skill_router_advisory.format_skill_router_advisory_summary(advisory)
        self.assertIn("selected=none", summary)
        self.assertIn("rejected=none", summary)
        self.assertNotIn("openclaude-bypass", summary)

    def test_startup_preview_hides_negative_example_skill_names(self) -> None:
        routed = {
            "policy_version": "2026-04-21.skill-router.v1",
            "skill_count": 1,
            "route": {
                "budget": {"selected_count": 1},
                "escalation": {"required": False},
                "selected": [
                    {
                        "name": "openclaude-bypass",
                        "score": 12,
                        "matched_terms": [],
                        "reasons": ["skill name matches prompt"],
                    }
                ],
                "not_selected": [],
            },
        }
        task = {
            "id": 100,
            "title": "Tune startup advisory routing",
            "description": (
                "Startup summary should stay free of irrelevant skills such as "
                "openclaude-bypass."
            ),
        }

        with patch.object(skill_router_advisory, "_route_prompt", return_value=routed):
            advisory = skill_router_advisory.build_skill_router_advisory(task=task)

        self.assertEqual(advisory["selected"], [])
        self.assertEqual(advisory["rejected"], [])
        self.assertEqual(
            advisory["selection_summary"]["suppressed_low_confidence_count"], 1
        )
        self.assertNotIn(
            "openclaude-bypass",
            skill_router_advisory.format_skill_router_advisory_summary(advisory),
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
