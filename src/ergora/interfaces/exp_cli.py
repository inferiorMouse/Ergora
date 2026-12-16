"""Inspect experiment evidence and manage staged RSI decisions."""

import json
import sqlite3
import sys
from contextlib import suppress
from pathlib import Path

from ergora.improvement import rsi_custody
from ergora.operations import experience
from ergora.storage.assets import canonical_json_bytes, read_regular_bytes
from ergora.storage.state import State

_ACTIONS = {
    "list": experience.list_runs, "show": experience.show_run, "failures": experience.cluster_failures,
    "diff": experience.diff_runs, "read": experience.read_ref, "inspect": experience.inspect_incidents,
    "dismiss": experience.dismiss_advisory, "triage": experience.triage_packet,
    "decisions": rsi_custody.list_optimizations, "adopt": rsi_custody.record_verification_and_adopt,
    "assess": experience.assess_adoption, "revert": rsi_custody.revert_adoption,
}


def register_exp_parser(commands):
    exp = commands.add_parser("exp", help="Inspect experiment evidence and manage RSI decisions")
    exp.set_defaults(command="exp")
    actions = exp.add_subparsers(dest="operation", required=True)

    def action(name, help_text):
        parser = actions.add_parser(name, help=help_text)
        if name in {"adopt", "assess", "revert"}:
            parser.add_argument("--id", dest="optimization_id", required=True)
            if name != "assess":
                parser.add_argument("--expected-revision", required=True, type=int)
        else:
            parser.add_argument("--project", required=name in {"inspect", "dismiss"})
        parser.add_argument("--json", action="store_true")
        return parser

    inventory = action("list", "List runs across lifecycle states")
    inventory.add_argument("--workflow")
    inventory.add_argument("--status")
    inventory.add_argument("--since", metavar="ISO")
    inventory.add_argument("--limit", type=int, default=20)
    inventory.add_argument("--cursor")

    show = action("show", "Inspect attempts, settlements, incidents and authorized references")
    show.add_argument("run_id")
    show.add_argument("--round", type=int, dest="round_number")
    show.add_argument("--leaf")
    show.add_argument("--attempt")

    failures = action("failures", "Group failures from the forward event stream")
    failures.add_argument("--window-runs", type=int, default=30)
    failures.add_argument("--group-by", choices=("signature", "failure_kind", "node"), default="signature")

    diff = action("diff", "Compare two run snapshots")
    diff.add_argument("run_a")
    diff.add_argument("run_b")
    diff.add_argument("--round-a", type=int)
    diff.add_argument("--round-b", type=int)
    diff.add_argument("--leaf")

    read = action("read", "Read an authorized byte slice from a run")
    read.add_argument("run_id")
    read.add_argument("--ref", required=True, dest="ref_id")
    read.add_argument("--offset", type=int, default=0)
    read.add_argument("--length", type=int, default=16384)
    read.add_argument("--grep", metavar="REGEX", dest="grep_pattern")

    inspect = action("inspect", "Verify incident evidence without invoking an agent")
    inspect.add_argument("--run", action="append", dest="run_ids", required=True)
    inspect.add_argument("--milestone", required=True)
    inspect.add_argument("--out", type=Path, dest="out_dir")

    dismiss = action("dismiss", "Dismiss a project cluster for this version of Ergora")
    dismiss.add_argument("--cluster", dest="cluster_key", required=True)
    dismiss.add_argument("--reason")

    triage = action("triage", "Reserve a sealed incident and record a read-only triage decision")
    triage.add_argument("--packet", type=Path, required=True)
    triage.add_argument("--policy", type=Path, help="JSON observer budget and structured decision")
    triage.add_argument("--budget-ratio", type=float)
    action("decisions", "List staged and historical optimization decisions")
    adopt = action("adopt", "Check a signed replay receipt and optionally approve adoption")
    adopt.add_argument("--selected-digest", required=True)
    adopt.add_argument("--verification", dest="verification_receipt", type=Path, required=True)
    adopt.add_argument("--approve", dest="operator_approved", action="store_true")
    action("assess", "Measure downstream exposure and recurrence")
    action("revert", "Restore the prior selection").add_argument("--reason", required=True)


def _document(path):
    value = json.loads(read_regular_bytes(path, max_bytes=65536, reject_symlink_ancestors=True))
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


def handle_exp(args):
    state = State(args.home, read_only=args.operation not in {"dismiss", "triage", "adopt", "assess", "revert"}, existing_only=True)
    options = {k: v for k, v in vars(args).items() if k not in {"home", "command", "operation", "group", "json"}}
    try:
        for key in ("packet", "policy", "verification_receipt"):
            if options.get(key) is not None:
                options[key] = _document(options[key])
        result = _ACTIONS[args.operation](state, **options)
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"Invalid experiment document: {error}") from error
    except sqlite3.Error as error:
        raise ValueError(f"Cannot access experiment evidence: {error}") from error
    print(canonical_json_bytes(result).decode())
    if args.operation == "show" and not args.json:
        maybe_emit_advisory(state, result)
    return 0


def maybe_emit_advisory(state, run, *, json_mode: bool = False, stream=None) -> dict | None:
    """A failed advisory lookup or unavailable stderr cannot change a run's outcome."""
    with suppress(Exception):
        if run.get("status") in {"running", "stopping"}:
            return None
        hint = (run["rsi_advisory"] if "rsi_advisory" in run else
                experience.advisory_hint(state, run["run_id"], project=run.get("project")))
        if hint and not json_mode:
            print(f"RSI Advisory Hint — {hint['summary']} (cluster {hint['cluster_key']})\n"
                  "Inspect this failure and investigate a fix?\n"
                  f"  {hint['inspect_command']}\n"
                  f"  {hint['triage_command']}\n"
                  f"  {hint['dismiss_command']}", file=stream if stream is not None else sys.stderr)
        return hint
    return None
