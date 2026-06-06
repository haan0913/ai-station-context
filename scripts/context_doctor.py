from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from context_service import ContextService  # noqa: E402
from operations import query_operator_status  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect the live AI_STATION context runtime, readiness, and plan alignment.")
    parser.add_argument("--profile", default="base")
    parser.add_argument("--session-mode", default="interactive", choices=("interactive", "automation"))
    parser.add_argument("--agent-id", default="context-doctor")
    args = parser.parse_args()

    service = ContextService()
    package = service.build_context_package(
        agent_id=args.agent_id,
        session_mode=args.session_mode,
        profile=args.profile,
    )
    report = {
        "operator_status": query_operator_status(),
        "health": service.get_health_summary(),
        "ready": service.get_ready_summary(),
        "plan_alignment": package.get("plan_alignment", {}),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
