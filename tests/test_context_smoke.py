from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_ROOT = PROJECT_ROOT / "scripts"
for path in (PROJECT_ROOT, SCRIPTS_ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import context_smoke  # noqa: E402


class ContextSmokeBoundedFutureTests(unittest.TestCase):
    def test_run_parallel_preserves_submission_order(self) -> None:
        results = context_smoke._run_parallel(
            "ordered",
            [
                lambda: {"value": "first"},
                lambda: {"value": "second"},
            ],
            workers=2,
            timeout_seconds=5,
        )

        self.assertEqual([item["value"] for item in results], ["first", "second"])

    def test_run_parallel_times_out_and_cancels_unfinished_futures(self) -> None:
        with self.assertRaises(context_smoke.SmokeTimeoutError) as raised:
            context_smoke._run_parallel(
                "slow phase",
                [lambda: time.sleep(0.05) or {"value": "slow"}],
                workers=1,
                timeout_seconds=0,
            )

        self.assertIn("slow phase timed out", str(raised.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
