"""Inspect experiment evidence and manage staged RSI decisions."""

import json
import shlex
import sqlite3
import sys
from contextlib import suppress
from pathlib import Path

import yaml

from ergora.improvement import incident_clusters, rsi_custody
from ergora.operations import experience
from ergora.storage.artifact_query import MAX_OUTPUT_BYTES
from ergora.storage.assets import canonical_json_bytes, read_regular_bytes
from ergora.storage.state import State

_ACTIONS = {
    "list": experience.list_runs, "show": experience.show_run, "failures": experience.cluster_failures,
    "diff": experience.diff_runs, "read": experience.read_ref, "inspect": experience.inspect_incidents,
    "dismiss": experience.dismiss_advisory, "triage": experience.triage_packet,
    "decisions": rsi_custody.list_optimizations, "adopt": rsi_custody.record_verification_and_adopt,
    "verify": rsi_custody.verify_candidate_in_subprocess, "reconcile": rsi_custody.reconcile_optimization,
    "assess": experience.assess_adoption, "revert": rsi_custody.revert_adoption,
}


_DECISIONS = {"adopt", "assess", "revert", "verify", "reconcile"}


def register_exp_parser(commands):
    exp = commands.add_parser("exp", help="Inspect experiment evidence and manage RSI decisions")
    exp.set_defaults(command="exp")
    actions = exp.add_subparsers(dest="operation", required=True)

    def action(name, help_text):
        parser = actions.add_parser(name, help=help_text)
        if name in _DECISIONS:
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
    verify = action("verify", "Run a trusted verifier and emit a signed replay receipt")
    for name in ("before", "after", "verifier"):
        verify.add_argument("--" + name, required=True, type=Path)
    verify.add_argument("--timeout", default=30, type=float, help="Seconds per replay phase")
    verify.add_argument("--reported-cost-complete", action="store_true")
    verify.add_argument("--delta-cost", required=True, type=float)
    verify.add_argument("--path-b-authorized", action="store_true")
    verify.add_argument("--ledger", type=Path, help="JSON incremental cost and avoided failure ledger")
    reconcile = action("reconcile", "Resolve an interrupted optimization")
    reconcile.add_argument("--resolution", choices=("abort", "retry"), required=True)
    adopt = action("adopt", "Check a signed replay receipt and optionally approve adoption")
    adopt.add_argument("--selected-digest", required=True)
    adopt.add_argument("--verification", dest="verification_receipt", type=Path, required=True)
    adopt.add_argument("--approve", dest="operator_approved", action="store_true")
    action("assess", "Measure downstream exposure and recurrence")
    action("revert", "Restore the prior selection").add_argument("--reason", required=True)


def _document(path):
    value = json.loads(read_regular_bytes(path, max_bytes=MAX_OUTPUT_BYTES, reject_symlink_ancestors=True))
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


def _options(args):
    options = {k: v for k, v in vars(args).items() if k not in {"home", "command", "operation", "group", "json"}}
    for key in ("packet", "policy", "verification_receipt", "ledger"):
        if options.get(key) is not None:
            options[key] = _document(options[key])
    if args.operation == "verify":
        options["replay"] = rsi_custody.CandidateReplay(**{k: options.pop(k) for k in
            ("before", "after", "verifier", "reported_cost_complete", "delta_cost", "path_b_authorized", "ledger")})
    if args.operation == "adopt":
        options["promotion"] = rsi_custody.Promotion(options.pop("verification_receipt"), options.pop("selected_digest"),
                                                     options.pop("operator_approved"))
    return options


def render_advisory(hint):
    inspect, triage, dismiss = (hint["actions"][name] for name in ("inspect", "triage", "dismiss"))
    runs = [arg for run in inspect["run_ids"] for arg in ("--run", run)]
    return {**hint,
            "inspect_command": shlex.join(["ergora", "exp", "inspect", "--project", inspect["project"], *runs,
                                           "--milestone", inspect["milestone"], "--out", "incident"]),
            "triage_command": shlex.join(["ergora", "exp", "triage", "--packet", "incident/incident-packet.json",
                                          "--project", triage["project"]]),
            "dismiss_command": shlex.join(["ergora", "exp", "dismiss", "--project", dismiss["project"],
                                           "--cluster", dismiss["cluster_key"]])}


def _decision(doc):
    result = dict(doc)
    if triage := doc.get("triage"):
        role = triage["triage_skill_role"]
        result["triage"] = {k: v for k, v in triage.items() if k != "triage_skill_role"}
        result["triage"]["skill"] = {"rsi_triage": "ergora-rsi-triage"}[role]
    if builder := doc.get("builder"):
        preset = {"code_repair": "dev-loop", "template_evolution": "template-forge"}[builder["builder_kind"]]
        mode = {"staged_no_advance": "--no-advance"}[builder["execution_mode"]]
        result["builder"] = {"preset": preset, "args": [mode, "--acceptance-isolation", builder["isolation"]],
                             "auto_accept": builder["auto_accept"], "final_accept": builder["final_accept"],
                             "acceptance_isolation": builder["isolation"]}
    return result


def _render(result):
    if hint := result.get("rsi_advisory"):
        result = {**result, "rsi_advisory": render_advisory(hint)}
    if "decisions" in result:
        result = {**result, "decisions": [_decision(doc) for doc in result["decisions"]]}
        if len(canonical_json_bytes(result)) >= MAX_OUTPUT_BYTES:
            return incident_clusters.bounded_lists(result)
    return _decision(result)


def handle_exp(args):
    state = State(args.home, read_only=args.operation not in _DECISIONS | {"dismiss", "triage"}, existing_only=True)
    try:
        result = _render(_ACTIONS[args.operation](state, **_options(args)))
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"Invalid experiment document: {error}") from error
    except sqlite3.Error as error:
        raise ValueError(f"Cannot access experiment evidence: {error}") from error
    output = "" if args.json else yaml.safe_dump(result, allow_unicode=True, sort_keys=False)
    if output and len(output.encode()) <= MAX_OUTPUT_BYTES:
        print(output, end="")
    else:
        print(canonical_json_bytes(result).decode())
    if args.operation == "show" and not args.json:
        maybe_emit_advisory(state, result)
    return 0


def maybe_emit_advisory(state, run, *, stream=None) -> dict | None:
    """A failed advisory lookup or unavailable stderr cannot change a run's outcome."""
    with suppress(Exception):
        if run.get("status") in {"running", "stopping"}:
            return None
        hint = (run["rsi_advisory"] if "rsi_advisory" in run else
                experience.advisory_hint(state, run["run_id"], project=run.get("project")))
        if hint:
            if "inspect_command" not in hint:
                hint = render_advisory(hint)
            print(f"RSI Advisory Hint — {hint['summary']} (cluster {hint['cluster_key']})\n"
                  "Inspect this failure and investigate a fix?\n"
                  f"  {hint['inspect_command']}\n"
                  f"  {hint['triage_command']}\n"
                  f"  {hint['dismiss_command']}", file=stream if stream is not None else sys.stderr)
        return hint
    return None
