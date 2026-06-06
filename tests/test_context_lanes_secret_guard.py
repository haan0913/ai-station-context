from __future__ import annotations

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from context_lanes import (
    build_context_lane_manifest,
    is_secret_like_source_path,
    validate_notebooklm_source_path,
)


class NotebookLMSecretGuardTests(unittest.TestCase):
    def test_secret_like_paths_are_notebooklm_unsafe(self) -> None:
        unsafe_paths = [
            "C:/AI_STATION/project/.env",
            "C:/AI_STATION/project/service-token.txt",
            "C:/AI_STATION/project/private.key",
            "C:/AI_STATION/project/credentials/config.json",
        ]

        for path in unsafe_paths:
            with self.subTest(path=path):
                self.assertTrue(is_secret_like_source_path(path))
                with self.assertRaises(ValueError):
                    validate_notebooklm_source_path(path)

    def test_public_markdown_source_path_is_notebooklm_safe(self) -> None:
        path = "C:/AI_STATION/hub/docs/context/CURRENT_CONTEXT_STATUS.md"

        self.assertFalse(is_secret_like_source_path(path))
        validate_notebooklm_source_path(path)

    def test_manifest_advertises_notebooklm_source_path_validator(self) -> None:
        manifest = build_context_lane_manifest()

        self.assertEqual(
            manifest["routing_policy"]["notebooklm"]["source_path_validator"],
            "validate_notebooklm_source_path",
        )


if __name__ == "__main__":
    unittest.main()
