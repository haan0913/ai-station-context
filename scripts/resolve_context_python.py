from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from runtime import get_runtime_status, resolve_context_python  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Resolve the active python runtime for ai-station-context.")
    parser.add_argument("--describe", action="store_true")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.describe:
        print(json.dumps(get_runtime_status(), ensure_ascii=False, indent=2))
        return 0

    print(resolve_context_python())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
