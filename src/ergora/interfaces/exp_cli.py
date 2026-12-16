"""Operator access to experiment evidence and optional advisory dismissal."""

import sqlite3
import sys
from contextlib import suppress
from pathlib import Path

from ergora.operations import experience
from ergora.storage.assets import canonical_json_bytes
from ergora.storage.state import State

_ACTIONS = {
    "list": experience.list_runs, "show": experience.show_run, "failures": experience.cluster_failures,
    "diff": experience.diff_runs, "read": experience.read_ref, "inspect": experience.inspect_incidents,
    "dismiss": experience.dismiss_advisory,
}


def register_exp_parser(commands):
    exp = commands.add_parser("exp", help="Inspect experiment evidence and manage RSI advisory hints")
    exp.set_defaults(command="exp")
    actions = exp.add_subparsers(dest="operation", required=True)

    def action(name, help_text):
        parser = actions.add_parser(name, help=help_text)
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


def handle_exp(args):
    state = State(args.home, read_only=args.operation != "dismiss", existing_only=True)
    options = {k: v for k, v in vars(args).items() if k not in {"home", "command", "operation", "group", "json"}}
    try:
        result = _ACTIONS[args.operation](state, **options)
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
                  f"  {hint['triage_command']} (requires Stage 2, unavailable in this build)\n"
                  f"  {hint['dismiss_command']}", file=stream if stream is not None else sys.stderr)
        return hint
    return None
