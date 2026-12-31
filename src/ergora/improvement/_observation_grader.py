"""Stdlib-only offline grader that replays pre-collected case observations for HostRunner."""

import json
import sys
from pathlib import Path


def _select_observation(document: object, arm: str, case_id: str, repeat: int) -> dict:
    if not isinstance(document, dict):
        raise ValueError("Observations file must contain a JSON object")
    root = document.get("observations") if "observations" in document else document
    if not isinstance(root, dict):
        raise ValueError("Observations table must be a JSON object keyed by arm")
    arm_cases = root.get(arm)
    if not isinstance(arm_cases, dict) or case_id not in arm_cases:
        raise ValueError(f"Missing observation for arm={arm!r}, case_id={case_id!r}")
    entry = arm_cases[case_id]
    if isinstance(entry, list):
        if repeat < 0 or repeat >= len(entry):
            raise ValueError(f"Missing observation for arm={arm!r}, case_id={case_id!r}, repeat={repeat}")
        item = entry[repeat]
    elif repeat == 0:
        item = entry
    else:
        raise ValueError(f"Expected list of repeat observations for arm={arm!r}, case_id={case_id!r}")
    if not isinstance(item, dict):
        raise ValueError(f"Observation for arm={arm!r}, case_id={case_id!r}, repeat={repeat} must be a JSON object")
    return item


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("Usage: _observation_grader.py <observations.json>", file=sys.stderr)
        return 2
    document = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    request = json.load(sys.stdin)
    arm = str(request["arm"])
    case_id = str(request["case_id"])
    repeat = int(request["repeat"])
    selected = _select_observation(document, arm, case_id, repeat)
    print(json.dumps(selected, sort_keys=True, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
