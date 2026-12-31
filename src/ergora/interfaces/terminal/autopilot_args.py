"""Register arguments for the Autopilot workflow commands."""

import argparse
from pathlib import Path
from typing import Any

from ergora.autopilot import handoff
from ergora.autopilot.coordination import engine
from ergora.autopilot.policy import profiles
from ergora.review import tiering


def _register_profile_parser(ops: Any) -> None:
    prof = ops.add_parser("profile", help="Save, list, inspect, or delete reusable Autopilot profiles")
    prof_ops = prof.add_subparsers(dest="profile_op", required=True)

    save_cmd = prof_ops.add_parser("save", help="Validate and save a YAML/TOML/JSON config as a reusable profile")
    save_cmd.add_argument("name", help="Profile name (e.g. train-opt)")
    save_cmd.add_argument("config", type=Path, help="Path to .yaml, .yml, .toml, or .json Autopilot config")
    save_cmd.add_argument("--no-overwrite", action="store_true", help="Fail if the profile already exists")

    prof_ops.add_parser("list", help="List saved Autopilot profiles")

    show_cmd = prof_ops.add_parser("show", help="Show a saved Autopilot profile")
    show_cmd.add_argument("name", help="Profile name")
    show_cmd.add_argument("--yaml", action="store_true", dest="as_yaml", help="Render profile as YAML")

    del_cmd = prof_ops.add_parser("delete", help="Delete a saved Autopilot profile")
    del_cmd.add_argument("name", help="Profile name")


def _register_handoff_parser(ops: Any) -> None:
    group = ops.add_parser("handoff", help="Export proposal handoffs and record operator-attested evidence")
    commands = group.add_subparsers(dest="handoff_op", required=True)

    export = commands.add_parser("export", help="Export a non-authorizing handoff from an accepted run")
    export.add_argument("run_id", help="Autopilot run ID")
    export.add_argument("--kind", choices=sorted(handoff.HANDOFF_KINDS), required=True)
    export.add_argument("--output-dir", type=Path, help="Also write a copy as handoff.json in this directory")
    export.add_argument("--notes", default="", help="Operator notes for the handoff")

    listing = commands.add_parser("list", help="List recorded handoffs for one run")
    listing.add_argument("run_id", help="Autopilot run ID")

    inspect = commands.add_parser("inspect", help="Read and validate a recorded handoff")
    inspect.add_argument("run_id", help="Autopilot run ID")
    inspect.add_argument("handoff_id", help="Recorded handoff ID")

    attach = commands.add_parser("attach-evidence", help="Attach evidence files with an explicit operator attestation")
    attach.add_argument("run_id", help="Autopilot run ID")
    attach.add_argument("handoff_id", help="Recorded handoff ID")
    attach.add_argument("--evidence-file", type=Path, action="append", required=True, help="Evidence file (repeatable)")
    attach.add_argument("--correctness", choices=("passed", "failed"), required=True, help="Operator-attested outcome")
    attach.add_argument("--metrics", type=Path, metavar="FILE", help="UTF-8 JSON object of operator-supplied metrics")
    attach.add_argument("--summary", default="", help="Operator summary of the evidence")

    verify = commands.add_parser("verify", help="Verify an operator-attested Autopilot JSON evidence packet and its referenced files")
    verify.add_argument("packet", type=Path, help="Path to the attested Autopilot JSON evidence packet")

    for parser in (export, listing, inspect, attach, verify):
        _add_output_format_argument(parser)


def _add_stream_arguments(parser: Any) -> None:
    parser.add_argument(
        "--stream",
        action="store_true",
        help="Stream live structured progress events to stderr while stdout stays clean JSON",
    )
    parser.add_argument(
        "--stream-format",
        choices=("human", "ndjson"),
        default="human",
        help="Format for --stream stderr progress output (default: human)",
    )


def _add_json_flag(parser: Any, *, help_text: str = "Alias for --format json") -> None:
    parser.add_argument("--json", action="store_true", help=help_text)


def _add_output_format_argument(parser: Any, *, default: str = "json", add_json: bool = True) -> None:
    parser.add_argument(
        "--format", choices=("json", "human"), default=default, dest="output_format",
        help=f"Output format: json or human-readable summary (default: {default})",
    )
    if add_json:
        _add_json_flag(parser)


def _add_run_output_arguments(parser: Any, *, add_json: bool = True) -> None:
    _add_output_format_argument(parser, add_json=add_json)
    parser.add_argument("--compact", action="store_true", help="Omit large inline text from JSON run output")


def _add_measurement_arguments(parser: Any) -> None:
    parser.add_argument("--measurement-provider", metavar="PATH:SYMBOL",
                        help="Trusted absolute Python file outside the workspace and host collector factory or instance")
    parser.add_argument("--measurement-provider-config", metavar="JSON_PATH_OR_INLINE_JSON",
                        help="Optional JSON object passed to the measurement provider factory")


def _add_counterfactual_arguments(parser: Any) -> None:
    parser.add_argument(
        "--counterfactual-provider",
        type=Path,
        metavar="SPEC_JSON",
        help="Trusted host-owned declarative JSON comparison provider spec outside workspace_dir "
             "(binds arms, key_file, and manifest+observations or a pre-signed comparison archive)",
    )


def _register_start_parser(ops: Any) -> None:
    start_cmd = ops.add_parser("start", help="Launch an Autopilot run from a config file or saved profile")
    _add_measurement_arguments(start_cmd)
    _add_counterfactual_arguments(start_cmd)
    start_cmd.add_argument("config", nargs="?", type=Path, help="Optional YAML/TOML/JSON config file")
    start_cmd.add_argument("--profile", help="Saved Autopilot profile name")
    start_cmd.add_argument("--json", action="store_true", help="Write JSON and use NDJSON for requested progress events")
    start_cmd.add_argument(
        "--codex-config", metavar="PATH",
        help="Inference settings only. Restricted Codex leaves pass --ignore-user-config and require an explicit "
             "config for a custom provider. Native tool and permission settings are ignored.",
    )
    start_cmd.add_argument(
        "--use-project-bindings", action="store_true", default=None,
        help="Resolve each workflow leaf from the project's bound role configuration "
             "(enables provider switching with a default backend_reason when not already set)",
    )
    start_cmd.add_argument("--project-skills", action=argparse.BooleanOptionalAction, default=None,
                           help="Enable or disable automatic project Skills while retaining explicit --leaf-skill selections")
    start_cmd.add_argument("--leaf-skill", action="append", metavar="LEAF=SELECTOR",
                           help="Attach a bundled <skill-id> or project:<name>@<sha256> to a full Agent leaf path (repeatable)")
    start_cmd.add_argument("--review-tier", choices=sorted(tiering.VALID_REVIEW_TIERS), help="Pair lenses on small packets or run all four axes")
    start_cmd.add_argument("--triage-prepass", choices=sorted(tiering.VALID_TRIAGE_MODES), help="Screen full reviews for blockers before specialist dispatch")
    start_cmd.add_argument("--re-review-mode", choices=sorted(tiering.VALID_RE_REVIEW_MODES), help="Reuse unaffected prior approvals or repeat all axes")
    start_cmd.add_argument("--prior-review", help="For a follow-up structured engineering-review run, supply a settled prior run ID and a new --review-packet")
    start_cmd.add_argument("--preflight", type=Path, help="Freeze a review preflight bundle alongside --review-packet")
    start_cmd.add_argument("--swap-review-models", action=argparse.BooleanOptionalAction, default=None,
                           help="Force or disable rotation among eligible reviewer families (automatic with --prior-review)")
    start_cmd.add_argument("--goal", help="Override or supply the run objective")
    start_cmd.add_argument("--preview", action="store_true", help="Preview composition and recommendations without running research or agents")
    start_cmd.add_argument("--with-design-council", action="store_true", help="Run independent offline critics before template-forge")
    start_cmd.add_argument("--council-url", action="append", help="Public URL for host-only research before the opening council")
    start_cmd.add_argument("--council-query", action="append", help="Public search keywords for a configured host research endpoint")
    start_cmd.add_argument("--council-neutral-lessons", action="store_true", help="Share only identical backend-neutral factual cards")
    start_cmd.add_argument("--council-round-one", type=Path, help="Opening design dossier for a focused exchange")
    start_cmd.add_argument("--council-disputes", type=Path, help="JSON array of disputed claims with category, claim and references")
    start_cmd.add_argument("--trust-advisory-writer-egress", action="store_true",
                           help="Accept residual writer isolation risk for a web-derived dossier without pausing at handoff")
    start_cmd.add_argument("--context-file", action="append", metavar="PATH",
                           help="Add a repository-relative UTF-8 context file (repeatable, up to 8 MiB each)")
    start_cmd.add_argument("--evidence-file", type=Path, action="append", metavar="PATH",
                           help="Freeze a local UTF-8 evidence file for this run (repeatable)")
    start_cmd.add_argument("--review-packet", type=Path, metavar="DIR",
                           help="Freeze the packet from ergora review prepare or the material/ directory from ergora review collect")
    start_cmd.add_argument("--repo-view", nargs="?", const="packet-head", metavar="COMMIT",
                           help="Freeze a repository view at a full commit OID (defaults to the review packet head)")
    start_cmd.add_argument("--workspace-dir", type=Path, metavar="DIR",
                           help="Explicit isolated workspace directory authorizing controlled local write/shell leaves")
    start_cmd.add_argument("--acceptance-arg", action="append", metavar="ARG",
                           help="Immutable host acceptance command argv token (repeatable, requires --workspace-dir; "
                                "use --acceptance-arg=--flag for dash-prefixed tokens)")
    start_cmd.add_argument("--acceptance-isolation", choices=sorted(profiles.VALID_ACCEPTANCE_ISOLATIONS),
                           help="Isolation mode for host acceptance_command (workspace or detached-worktree)")
    start_cmd.add_argument("--acceptance-read-only-detached", action="store_true",
                           help="Run host acceptance_command under the read_only_detached packager profile "
                                "(requires --acceptance-arg; defaults isolation to detached-worktree)")
    start_cmd.add_argument("--acceptance-timeout", type=int, help="Timeout in seconds for host acceptance_command (1-3600)")
    start_cmd.add_argument("--mode", choices=sorted(profiles.VALID_MODES),
                           help="Override leaf execution mode (text-only or task-mcp)")
    start_cmd.add_argument("--human-gate", action="append", default=[], metavar="NODE",
                           help="Insert a manual checkpoint on a DAG node path/suffix (repeatable)")
    start_cmd.add_argument("--auto-accept", action="store_true", help="Auto-accept eligible results. A request-changes review verdict still pauses at awaiting_acceptance")
    start_cmd.add_argument("--wall-seconds", type=int, help="Override execution wall_seconds budget")
    start_cmd.add_argument("--inactivity-timeout", type=int, help="Override leaf idle inactivity timeout in seconds")
    start_cmd.add_argument("--max-concurrency", type=int, help="Override max concurrent independent DAG leaves (1-8)")
    start_cmd.add_argument("--allow-tool", action="append", default=[], help="Authorize a frozen tool capability")
    start_cmd.add_argument("--max-rounds", type=int, help="Override max proposal/review revision rounds")
    start_cmd.add_argument("--checkpoint-ttl", type=int, help="Optional checkpoint expiration window in seconds")
    start_cmd.add_argument("--no-advance", action="store_true", help="Freeze manifest and stop before advancing leaves")
    start_cmd.add_argument(
        "--owner-receipts", action="store_true",
        help="Record original owner receipts on Linux for text-only or audited Task MCP leaves and manual final acceptance",
    )
    _add_run_output_arguments(start_cmd, add_json=False)
    _add_stream_arguments(start_cmd)


def _register_run_parsers(ops: Any) -> None:
    _register_start_parser(ops)
    advance_cmd = ops.add_parser("advance", help="Continue a runnable workflow or retry eligible failed leaves")
    _add_measurement_arguments(advance_cmd)
    _add_counterfactual_arguments(advance_cmd)
    advance_cmd.add_argument("run_id", help="Autopilot run ID")
    advance_cmd.add_argument(
        "--retry-failed",
        action="store_true",
        help="Retry failed read-only Agent leaves in a failed run while reusing verified completed siblings",
    )
    _add_run_output_arguments(advance_cmd)
    _add_stream_arguments(advance_cmd)

    decide_cmd = ops.add_parser("decide", help="Choose an action offered by a pending Autopilot checkpoint")
    _add_measurement_arguments(decide_cmd)
    _add_counterfactual_arguments(decide_cmd)
    decide_cmd.add_argument("run_id", help="Autopilot run ID")
    decide_cmd.add_argument("action", choices=engine.DECISION_ACTIONS)
    decide_cmd.add_argument("--note", help="Operator feedback or acceptance note (required for revise)")
    decide_cmd.add_argument("--waive-slice-budget", metavar="REASON", help="Record an explicit slice budget waiver on final approval")
    decide_cmd.add_argument("--adjudicate", action="append", metavar="JSON",
                            help="Final P0/P1 approval with finding_id or finding_ids (2-64, requires --decision-id, "
                                 "optional cluster_id checksum), disposition (dismissed or accepted-risk), "
                                 "reason, evidence_ref and optional actor (repeatable, up to 64 findings)")
    decide_cmd.add_argument("--adjudicate-file", type=Path, help="JSON array of finding adjudications for final approval")
    decide_cmd.add_argument("--decision-id", help="Expected pending decision_id to prevent duplicate approvals")
    decide_cmd.add_argument("--wall-seconds", type=int, help="New total budget.wall_seconds ceiling for action=extend")
    decide_cmd.add_argument("--max-rounds", type=int, help="New total budget.max_rounds ceiling for action=extend")
    decide_cmd.add_argument("--to-round", type=int, help="Historical round number to roll back to for action=rollback")
    decide_cmd.add_argument(
        "--fallback-backend",
        help="Explicit operator-approved fallback backend for action=retry on provider_quota_exhausted or provider_content_policy_rejected pauses",
    )
    decide_cmd.add_argument(
        "--fallback-model",
        help="Optional explicit model for --fallback-backend on provider_quota_exhausted or provider_content_policy_rejected pauses",
    )
    decide_cmd.add_argument(
        "--carryover-blocker",
        action="append",
        default=None,
        metavar="ID",
        help="Explicitly carry an advisory blocker handoff ID into the next revision round (repeatable)",
    )
    decide_cmd.add_argument("--no-advance", action="store_true", help="Record decision without auto-resuming")
    _add_run_output_arguments(decide_cmd)
    _add_stream_arguments(decide_cmd)

    pause_cmd = ops.add_parser(
        "pause", help="Set a human checkpoint on the first unfinished leaf",
        description="Pause before the first unfinished leaf or after a leaf already approved or running. "
                    "The scheduler honors the checkpoint on advance and in later rounds. No running work is cancelled.",
    )
    pause_cmd.add_argument("run_id", help="Autopilot run ID")
    _add_output_format_argument(pause_cmd)

    stop_cmd = ops.add_parser("stop", help="Stop an active or paused Autopilot run immediately")
    _add_measurement_arguments(stop_cmd)
    stop_cmd.add_argument("run_id", help="Autopilot run ID")
    stop_cmd.add_argument("--reason", help="Explicit operator stop reason")
    _add_output_format_argument(stop_cmd)

    status_cmd = ops.add_parser("status", help="Inspect state, pending decisions and recent events")
    status_cmd.add_argument("run_id", help="Autopilot run ID")
    status_cmd.add_argument("--events", action="store_true", help="Include recent structured progress events")
    status_cmd.add_argument("--events-limit", type=int, default=50, help="Max recent events when --events is set")
    _add_run_output_arguments(status_cmd)

    show_cmd = ops.add_parser("show", help="Read the verified run record as JSON")
    show_cmd.add_argument("run_id", help="Autopilot run ID")

    events_cmd = ops.add_parser("events", help="Read structured progress events for an Autopilot run")
    events_cmd.add_argument("run_id", help="Autopilot run ID")
    events_cmd.add_argument("--after", type=int, default=0, help="Return events with seq strictly greater than SEQ")
    events_cmd.add_argument("--limit", type=int, default=200, help="Maximum number of events to return (1-1000)")
    events_cmd.add_argument("--ndjson", action="store_true", help="Emit one JSON event per line instead of an envelope")

    runs_cmd = ops.add_parser("list", help="List recorded Autopilot runs")
    runs_cmd.add_argument("--project", help="Filter runs by project ID")
    _add_output_format_argument(runs_cmd)


def register_autopilot_parser(commands: Any) -> None:
    """Register the Autopilot execution lifecycle."""
    ap = commands.add_parser("run", help="Start, inspect and control Autopilot runs")
    ap.set_defaults(command="run")
    ops = ap.add_subparsers(dest="operation", required=True, metavar="ACTION")
    _register_run_parsers(ops)
    _register_handoff_parser(ops)

    resolve = ops.add_parser("resolve", help="Resolve an uncertain external Job or agent external wait")
    resolve.add_argument("op_id")
    actions = resolve.add_mutually_exclusive_group(required=True)
    actions.add_argument("--attach", metavar="HANDLE", help="Bind the original Job handle")
    actions.add_argument("--confirm-absent", dest="action", action="store_const", const="confirm_absent", help="Confirm no Job was created")
    actions.add_argument("--abandon", dest="action", action="store_const", const="abandon", help="Stop graph; clean up attached Job (agent waits stay operator-managed)")
    actions.add_argument("--complete", dest="action", action="store_const", const="complete", help="Mark an agent external wait complete")
    resolve.add_argument("--note", help="Record the reason for this decision")
    resolve.add_argument("--json", action="store_true")

    init_cmd = ops.add_parser("init", help="Write a starter Autopilot YAML config")
    init_cmd.add_argument("--workflow", default="training-optimization-loop",
                          help="Default %(default)s needs --workspace-dir at start.")
    init_cmd.add_argument("--out", type=Path, help="Create a new file instead of writing to stdout")

    _register_profile_parser(ops)

    distill_cmd = ops.add_parser("distill", help="Inspect verified terminal evidence for one local lesson")
    distill_cmd.add_argument("run_id", help="Autopilot run ID")
    distill_cmd.add_argument("--backend", help="Opt-in backend for synthesizing an ambiguous terminal signal")
    distill_cmd.add_argument("--model", help="Optional model when --backend is set")
    distill_cmd.add_argument(
        "--effort",
        choices=sorted(profiles.VALID_EFFORTS),
        help="Optional reasoning effort when --backend is set",
    )
    distill_cmd.add_argument("--codex-config", help="Optional Codex config.toml path when --backend is codex")

    note_cmd = ops.add_parser("note", help="Append non-blocking operator guidance to an active or paused Autopilot run")
    note_cmd.add_argument("run_id", help="Autopilot run ID")
    note_cmd.add_argument("--note", help="Operator guidance text")
    note_cmd.add_argument("--note-file", type=Path, metavar="PATH", help="Read UTF-8 operator guidance from a file")
    note_cmd.add_argument("--source", default="operator-guidance", help="Guidance source label")
    _add_run_output_arguments(note_cmd)

    cp_cmd = ops.add_parser("checkpoint", help="Add or remove a human checkpoint on any DAG node of a run")
    cp_cmd.add_argument("run_id", help="Autopilot run ID")
    cp_cmd.add_argument("node", help="DAG node path, unique suffix (e.g. kernel/assess), or final_accept")
    cp_cmd.add_argument("--mode", choices=("human", "auto"), required=True)
    cp_cmd.add_argument("--when", choices=("before", "after", "both"), help="Pause timing relative to node execution")
    cp_cmd.add_argument(
        "--decision-id",
        help="Displayed pending decision_id required when this edit releases an active pause",
    )

    export_slice = ops.add_parser(
        "export-slice-result",
        help="Export a verified slice_result JSON from a settled Autopilot slice review run",
    )
    export_slice.add_argument("run_id", help="Settled Autopilot slice review run ID")
    export_slice.add_argument("--out", type=Path, help="Optional output file path (written atomically)")
    export_slice.add_argument("--max-result-bytes", type=int, default=8_388_608)
