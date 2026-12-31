"""Inspect experiment evidence and manage staged RSI decisions."""

import json
import os
import shlex
import shutil
import sqlite3
import sys
from contextlib import suppress
from pathlib import Path

import yaml

from ergora.improvement import incident_clusters, rsi_custody, rsi_feedback, template_forge_compare
from ergora.operations import experience, rsi_observability
from ergora.stdio import emit_utf8
from ergora.storage import assets
from ergora.storage.artifact_query import MAX_OUTPUT_BYTES
from ergora.storage.assets import canonical_json_bytes, canonical_sha256, read_regular_bytes
from ergora.storage.state import State, resolve_home


def _verify_comparison(state, **options):
    return rsi_custody.verify_comparison_optimization(state, **options)["verification_receipt"]


def _compare_arms(state, **options):
    out_path = options.pop("archive_out")
    archive, summary = template_forge_compare.run_comparison(state, **options)
    _write_exclusive_archive(out_path, archive)
    return {**summary, "out": str(out_path)}


_ACTIONS = {
    "list": experience.list_runs, "show": experience.show_run, "failures": experience.cluster_failures,
    "telemetry": rsi_observability.bucketed_telemetry, "audit": rsi_observability.passive_affordance_audit,
    "trajectories": rsi_observability.trajectory_view,
    "opportunities": rsi_observability.positive_opportunities,
    "scaffold-forge": rsi_observability.scaffold_forge_from_opportunity,
    "compare": _compare_arms,
    "diff": experience.diff_runs, "read": experience.read_ref, "inspect": experience.inspect_incidents,
    "dismiss": rsi_observability.dismiss_advisory, "triage": experience.triage_packet,
    "decisions": rsi_custody.list_optimizations, "history": rsi_custody.optimization_history,
    "adopt": rsi_custody.record_verification_and_adopt,
    "receipt": rsi_custody.verification_receipt, "feedback": experience.record_feedback,
    "verify": rsi_custody.verify_candidate_in_subprocess,
    "verify-comparison": _verify_comparison,
    "reconcile": rsi_custody.reconcile_optimization,
    "assess": experience.assess_adoption, "revert": rsi_custody.revert_adoption,
    "eval-schedule": experience.schedule_evaluation, "eval-observe": experience.observe_evaluation,
    "eval-adjudicate": experience.adjudicate_evaluation, "eval-summary": experience.evaluation_summary,
}


_RECEIPTS = {"verify", "verify-comparison", "receipt"}
_DECISIONS = {"adopt", "assess", "revert", "verify", "reconcile"}
_ID_SCOPED = _DECISIONS | {"receipt", "history"}
_WRITES = _DECISIONS | {"verify-comparison", "dismiss", "triage", "feedback", "eval-schedule", "eval-observe", "eval-adjudicate"}
_TRUST_KEY_MAX_BYTES = 4096


def register_exp_parser(commands):
    exp = commands.add_parser("exp", help="Inspect experiment evidence and manage RSI decisions")
    exp.set_defaults(command="exp")
    actions = exp.add_subparsers(dest="operation", required=True)

    def action(name, help_text):
        parser = actions.add_parser(name, help=help_text, description=help_text)
        if name in _ID_SCOPED:
            parser.add_argument("--id", dest="optimization_id", required=True, help="Optimization ID from exp decisions")
            if name not in {"assess", "history"}:
                parser.add_argument("--expected-revision", required=True, type=int, help="Current revision from exp decisions")
        else:
            parser.add_argument(
                "--project",
                required=name in {"inspect", "dismiss", "feedback", "verify-comparison", "scaffold-forge"},
                help="Scope the operation to this project ID",
            )
        parser.add_argument("--json", action="store_true", help="Print the result as JSON")
        return parser

    inventory = action("list", "List runs across lifecycle states")
    inventory.add_argument("--workflow", help="Filter by workflow ID or preset")
    inventory.add_argument("--status", help="Filter by run status")
    inventory.add_argument("--since", metavar="ISO", help="Show runs updated at or after this ISO timestamp")
    inventory.add_argument("--limit", type=int, default=20, help="Maximum runs per page (default %(default)s)")
    inventory.add_argument("--cursor", help="Continue from next_cursor in the previous page")

    show = action("show", "Inspect attempts, settlements, incidents and authorized references")
    show.add_argument("run_id", help="Run ID from exp list")
    show.add_argument("--round", type=int, dest="round_number", help="Select a round by number, starting at 1")
    show.add_argument("--leaf", help="Select a workflow leaf by path")
    show.add_argument("--attempt", help="Select a specific agent run ID")

    failures = action("failures", "Group failures from the forward event stream")
    failures.add_argument("--window-runs", type=int, default=30, help="Number of recent runs to inspect (1 to 1000, default %(default)s)")
    failures.add_argument("--group-by", choices=incident_clusters.GROUPINGS, default="signature",
                          help="Group failures within each workflow version by this field (default %(default)s)")
    failures.add_argument("--workflow", help="Filter by workflow ID before selecting the run window")

    for name, description in (
        ("telemetry", "Summarize outcomes, timing, usage and passive surface telemetry by workflow and input size"),
        ("audit", "Inspect tool error bursts, permission denials and grants with no observed use"),
        ("trajectories", "Show per-run outcomes, retries and review signals, including successful runs"),
        ("opportunities", "Discover positive efficiency, simplification/unhobbling, reliability and capability opportunities"),
    ):
        view = action(name, description)
        view.add_argument("--extra-home", metavar="PATH", type=Path, action="append", dest="extra_homes", default=[],
                          help="Include another existing Ergora home in the same read-only run window (repeatable)")
        view.add_argument("--workflow", help="Filter by workflow ID before selecting the run window")
        view.add_argument("--window", "--limit", dest="window_runs", metavar="N", type=int, default=50,
                          help="Inspect the N most recently updated matching runs (1 to 1000, default %(default)s)")
        if name == "opportunities":
            view.add_argument(
                "--objective",
                choices=("efficiency", "capability", "simplification", "reliability"),
                help="Filter opportunities by predeclared improvement objective",
            )

    scaffold = action(
        "scaffold-forge",
        "Build an advisory template-forge brief and comparison manifest skeleton from an opportunity_key",
    )
    scaffold.add_argument(
        "--opportunity",
        dest="opportunity_key",
        required=True,
        help="Opportunity key from exp opportunities",
    )
    scaffold.add_argument("--workflow", help="Filter by workflow ID before selecting the run window")
    scaffold.add_argument(
        "--window", "--limit", dest="window_runs", metavar="N", type=int, default=50,
        help="Inspect the N most recently updated matching runs (1 to 1000, default %(default)s)",
    )
    scaffold.add_argument(
        "--extra-home", metavar="PATH", type=Path, action="append", dest="extra_homes", default=[],
        help="Include another existing Ergora home in the same read-only run window (repeatable)",
    )
    scaffold.add_argument(
        "--out", type=Path, metavar="DIR",
        help="Write forge_task.md, comparison_manifest_template.json, and scaffold.json into a new directory (fails closed if it exists)",
    )

    compare = action(
        "compare",
        "Run HostRunner.compare with pinned observations and emit a host-signed comparison archive",
    )
    compare.add_argument(
        "--manifest", dest="manifest_path", type=Path, required=True,
        help="Comparison manifest JSON file declaring cases, scope, objective, and limits",
    )
    compare.add_argument(
        "--arm", dest="arm_specs", action="append", metavar="ROLE=DIR", required=True,
        help="Comparison arm role and compiled manifest or workflow bundle directory (repeatable)",
    )
    compare.add_argument(
        "--observations", dest="observations_path", type=Path, required=True,
        help="Pre-collected case observations JSON file (symlink-safe)",
    )
    compare.add_argument(
        "--key-file", dest="key_path", type=Path, required=True,
        help="Regular file containing the host HMAC key (32 to 4096 bytes)",
    )
    compare.add_argument(
        "--out", type=Path, required=True,
        help="New file path for the signed comparison archive (exclusive atomic 0600 write)",
    )
    compare.add_argument(
        "--deps-dir", type=Path,
        help="Optional staged dependency directory (agent/<digest>, workflow/<digest>) for raw workflow bundles",
    )
    compare.add_argument(
        "--timeout", type=float, default=30.0,
        help="Seconds per grader observation (default %(default)s)",
    )

    diff = action("diff", "Compare two run snapshots")
    diff.add_argument("run_a", help="First run ID")
    diff.add_argument("run_b", help="Second run ID or the same ID to compare rounds within one run")
    diff.add_argument("--round-a", type=int, help="Select a round from the first run")
    diff.add_argument("--round-b", type=int, help="Select a round from the second run")
    diff.add_argument("--leaf", help="Compare only this workflow leaf path on both sides")

    read = action("read", "Read an authorized byte slice from a run")
    read.add_argument("run_id", help="Run ID that owns the evidence")
    read.add_argument("--ref", required=True, dest="ref_id", help="Evidence reference ID from exp show")
    read.add_argument("--offset", type=int, default=0, help="Starting byte offset or next_offset from the previous page")
    read.add_argument("--length", type=int, default=16384, help="Maximum bytes to read (default %(default)s)")
    read.add_argument("--grep", metavar="REGEX", dest="grep_pattern", help="Return matching lines within the selected byte range")

    inspect = action("inspect", "Verify incident evidence without invoking an agent")
    inspect.add_argument("--run", action="append", dest="run_ids", required=True, help="Run ID to inspect (repeatable)")
    inspect.add_argument("--milestone", required=True, help="Milestone ID for the incident packet")
    inspect.add_argument("--out", type=Path, dest="out_dir", help="Directory for the sealed incident-packet.json")

    _feedback_arguments(action("feedback", "Attach independent evidence to a verified outcome"))

    dismiss = action("dismiss", "Dismiss a project failure cluster or positive opportunity for this version of Ergora")
    dismiss.add_argument("--cluster", "--opportunity", dest="cluster_key", required=True,
                         help="Cluster key from exp failures or opportunity_key from exp opportunities")
    dismiss.add_argument("--run", dest="run_id", help="Verify this specific witness, including outside the recent window")
    dismiss.add_argument("--reason", help="Record why this advisory was dismissed")

    triage = action("triage", "Reserve a sealed incident and record a read-only triage decision")
    triage.add_argument("--packet", type=Path, required=True, help="Sealed JSON packet from exp inspect")
    triage.add_argument("--policy", type=Path, help=(
        "JSON object with optional budget_ratio (<=0.05), campaign_budget {tokens,wall_seconds}, "
        "decision {decision_kind: NoChange, reason} or {decision_kind: RsiProposal, proposal}. "
        "Proposal fields include cluster_key, layer, causal_signature, target {kind,id} "
        "(file|workflow|agent|skill), intervention_class, canonical_intervention, "
        "applicability_scope {project,workflow,node}, incumbent_digest and sibling_sweep."))
    triage.add_argument("--budget-ratio", type=float, help="Fraction of the campaign budget available for triage (at most 0.05)")
    action("decisions", "List current optimization decisions")
    history = action("history", "Page recorded optimization revisions in order")
    selection = history.add_mutually_exclusive_group()
    selection.add_argument("--after-revision", type=int, default=0, help="Continue after the previous page's next_after_revision")
    selection.add_argument("--revision", type=int, help="Show only this recorded revision")
    history.add_argument("--limit", type=int, default=50, help="Maximum revisions per page (1 to 1000, default %(default)s)")
    history.add_argument("--full", action="store_true", help="Include the exact stored heads")
    verify = action("verify", "Run a trusted verifier and emit a signed replay receipt")
    verify.description = (
        "Run verifier.py candidate-path <mode> on frozen copies. In replay mode the incumbent must exit 1 "
        "with empty stderr and the candidate must exit 0. In control mode the candidate must exit 0. "
        "The signed JSON on stdout includes the verdict. Save it with --out for exp adopt --verification. "
        "Recover a lost handoff with exp receipt using the current revision from exp decisions."
    )
    verify_comparison = action(
        "verify-comparison",
        "Authenticate a comparison archive and emit a signed verification receipt",
    )
    verify_comparison.description = (
        "Authenticate a 2-arm or 3-arm comparison archive against --trusted-archive-sha256 or --trust-key-file, "
        "record the comparison optimization decision, and emit its signed JSON receipt on stdout. "
        "Save it with --out for exp adopt --verification, or recover it with exp receipt."
    )
    receipt = action("receipt", "Recover the signed JSON receipt for a pending adoption")
    for parser in (verify, verify_comparison, receipt):
        parser.add_argument("--out", type=Path, help="Atomically save the signed JSON receipt without replacing a different file")
    verify_comparison.add_argument("--target-kind", choices=("workflow", "agent", "skill"), required=True,
                                   help="Kind of artifact compared in the archive")
    verify_comparison.add_argument("--target-id", required=True, help="Identifier of the target workflow, agent or skill")
    verify_comparison.add_argument(
        "--objective",
        dest="improvement_objective",
        choices=("efficiency", "capability", "simplification", "reliability"),
        required=True,
        help="Predeclared improvement objective matching the comparison archive",
    )
    verify_comparison.add_argument("--incumbent-digest", required=True, help="SHA-256 digest of the incumbent artifact")
    verify_comparison.add_argument("--candidate-digest", required=True, help="SHA-256 digest of the candidate artifact")
    verify_comparison.add_argument("--archive", type=Path, required=True, help="Sealed comparison archive JSON file")
    trust_anchor = verify_comparison.add_mutually_exclusive_group(required=True)
    trust_anchor.add_argument("--trusted-archive-sha256", help="Trusted SHA-256 digest of the comparison archive")
    trust_anchor.add_argument("--trust-key-file", type=Path, help="Regular file containing the HMAC trust key bytes (up to 4096 bytes)")
    verify_comparison.add_argument("--workflow", help="Optional workflow ID to include in applicability_scope")
    verify_comparison.add_argument("--node", help="Optional leaf node path to include in applicability_scope")
    verify_comparison.add_argument("--opportunity", dest="opportunity_key", help="Optional opportunity_key from exp opportunities linked to this comparison")
    verify.add_argument("--before", required=True, type=Path, help="Incumbent file or bundle directory")
    verify.add_argument("--after", required=True, type=Path, help="Candidate file or bundle directory")
    verify.add_argument("--verifier", required=True, type=Path, help="Trusted Python script for replay and control checks")
    verify.add_argument("--dep", dest="deps", action="append", type=Path, default=[], help="Pinned dependency bundle directory (repeatable)")
    verify.add_argument("--timeout", default=30, type=float, help="Seconds per replay phase")
    verify.add_argument("--reported-cost-complete", action="store_true", help="Confirm complete accounting or the verdict is inconclusive")
    verify.add_argument("--delta-cost", required=True, type=float,
                        help="Finite candidate cost minus incumbent cost. Positive values require --path-b-authorized and --ledger for eligibility")
    verify.add_argument("--path-b-authorized", action="store_true", help="Confirm authorization for a positive incremental cost")
    verify.add_argument("--ledger", type=Path, help="JSON incremental cost and avoided failure ledger")
    reconcile = action("reconcile", "Resolve an interrupted optimization")
    reconcile.add_argument("--resolution", choices=("abort", "retry"), required=True,
                           help="Reject the interrupted optimization (abort) or reserve it again (retry)")
    adopt = action("adopt", "Check a signed replay receipt and optionally approve adoption")
    adopt.description = (
        "Pass the signed JSON from exp verify --out, exp verify-comparison --out, or exp receipt --out to --verification. "
        "Use its selected_digest and the current optimization revision. Only eligible candidates can be approved."
    )
    adopt.add_argument("--selected-digest", required=True, help="Candidate digest selected in the signed receipt")
    adopt.add_argument("--verification", dest="verification_receipt", type=Path, required=True, help="Signed JSON receipt from exp verify or exp receipt")
    adopt.add_argument("--approve", dest="operator_approved", action="store_true", help="Approve adoption if the candidate is eligible")
    adopt.add_argument("--strict", action="store_true", help="Exit 1 for rejected or inconclusive verdicts after recording the result")
    action("assess", "Measure downstream exposure and recurrence")
    action("revert", "Restore the prior selection").add_argument("--reason", required=True, help="Record why the adoption is being reverted")
    _evaluation_arguments(actions.add_parser("eval", help="Register and audit prospective evaluations",
                                             description="Schedule an evaluation before observing or adjudicating its cases."))


def _evaluation_arguments(evaluation):
    commands = evaluation.add_subparsers(required=True)

    def command(name, description):
        parser = commands.add_parser(name, help=description, description=description)
        parser.set_defaults(operation="eval-" + name)
        parser.add_argument("--project", required=True, help="Project ID that owns the evaluation")
        if name != "schedule":
            parser.add_argument("--cohort", dest="cohort_digest", required=True, help="Cohort digest returned by exp eval schedule")
        if name in ("observe", "adjudicate"):
            parser.add_argument("--slot", dest="slot_id", required=True, help="Case slot ID in the scheduled cohort")
            parser.add_argument("--evidence-file", type=Path, help="Nonempty failure or human evidence (up to 1 MiB)")
        parser.add_argument("--json", action="store_true", help="Print the result as JSON")
        return parser

    schedule = command("schedule", "Freeze case slots and sample verified approvals before adjudication")
    schedule.add_argument("--plan", type=Path, required=True, help="JSON subject, slots and optional production policy")
    observe = command("observe", "Record a verified original run or operational failure once")
    observe.add_argument("--observation", type=Path, required=True, help="JSON status, violations and run_id or evidence")
    adjudicate = command("adjudicate", "Append an independent oracle result or human judgement")
    adjudicate.add_argument("--adjudication", type=Path, required=True, help="JSON oracle locator or independent human labels")
    adjudicate.add_argument("--human", action="store_true", help="Attest as operator. Corrections require supersedes_seq")
    summary = command("summary", "Read four separate denominators and unresolved audit bounds")
    summary.add_argument("--after-slot", help="Page slot details without changing the denominators")


def _feedback_arguments(feedback):
    feedback.add_argument("run_id", help="Run ID whose outcome is being assessed")
    feedback.add_argument("--kind", choices=rsi_feedback.KINDS, required=True, help="Type of feedback on the verified outcome")
    feedback.add_argument("--defect-class", required=True, help="Defect category in snake_case")
    feedback.add_argument("--summary", required=True, help="Concise observation (up to 512 characters)")
    feedback.add_argument("--leaf", help="Attribute feedback to this dispatched leaf path")
    evidence = feedback.add_mutually_exclusive_group(required=True)
    evidence.add_argument("--evidence-file", type=Path, help="Nonempty evidence file (up to 1 MiB)")
    evidence.add_argument("--evidence-run", help="Distinct run ID providing independent evidence")
    evidence.add_argument("--evidence-commit", help="Existing project commit providing independent evidence")


def _document(path):
    raw = read_regular_bytes(path, max_bytes=MAX_OUTPUT_BYTES, reject_symlink_ancestors=True)
    value = assets.parse_json(raw.decode("utf-8"), "experiment document", finite=True, bounded=True)
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


def _options(args):
    options = {k: v for k, v in vars(args).items() if k not in {"home", "command", "operation", "group", "json", "out", "strict"}}
    if args.operation == "show":
        options["summarize_sources"] = not args.json
    for key in ("packet", "policy", "verification_receipt", "ledger", "plan", "observation", "adjudication"):
        if options.get(key) is not None:
            options[key] = _document(options[key])
    if args.operation in ("eval-observe", "eval-adjudicate") and (path := options.pop("evidence_file")):
        options["evidence"] = read_regular_bytes(path, max_bytes=assets.INPUT_LIMIT, reject_symlink_ancestors=True)
    if args.operation == "verify":
        if args.out is not None and (args.out.exists() or args.out.is_symlink()):
            raise ValueError("Receipt output already exists. Choose a new file")
        options["replay"] = rsi_custody.CandidateReplay(**{k: options.pop(k) for k in
            ("before", "after", "verifier", "reported_cost_complete", "delta_cost", "path_b_authorized", "ledger", "deps")})
    if args.operation == "verify-comparison":
        if args.out is not None and (args.out.exists() or args.out.is_symlink()):
            raise ValueError("Receipt output already exists. Choose a new file")
        options["target"] = {"kind": options.pop("target_kind"), "id": options.pop("target_id")}
        archive_path = options.pop("archive")
        options["archive_bytes"] = read_regular_bytes(
            archive_path, max_bytes=assets.MAX_TREE_BYTES, reject_symlink_ancestors=True,
        )
        trust_key_file = options.pop("trust_key_file")
        if trust_key_file is not None:
            options["trust_key"] = read_regular_bytes(
                trust_key_file, max_bytes=_TRUST_KEY_MAX_BYTES, reject_symlink_ancestors=True,
            )
        scope = {"project": options["project"]}
        workflow = options.pop("workflow")
        if workflow is not None:
            scope["workflow"] = workflow
        node = options.pop("node")
        if node is not None:
            scope["node"] = node
        options["applicability_scope"] = scope
    if args.operation == "scaffold-forge" and args.out is not None:
        _validate_scaffold_out_dir(args.out)
    if args.operation == "compare":
        options.pop("project", None)
        if args.out is None:
            raise ValueError("exp compare requires --out")
        options["archive_out"] = _validate_archive_out_path(args.out)
        options["arm_paths"] = _parse_compare_arms(options.pop("arm_specs"))
    if args.operation == "adopt":
        options["promotion"] = rsi_custody.Promotion(options.pop("verification_receipt"), options.pop("selected_digest"),
                                                     options.pop("operator_approved"))
    return options


def render_advisory(hint, *, home=None):
    command = ["ergora"]
    if home is not None:
        command.extend(["--home", str(home)])
    if hint.get("kind") == "opportunity":
        opp = hint["actions"]["opportunities"]
        dismiss = hint["actions"]["dismiss"]
        opp_cmd = [*command, "exp", "opportunities", "--project", opp["project"]]
        if opp.get("workflow"):
            opp_cmd.extend(["--workflow", opp["workflow"]])
        return {
            **hint,
            "opportunities_command": shlex.join(opp_cmd),
            "dismiss_command": shlex.join([
                *command, "exp", "dismiss", "--project", dismiss["project"],
                "--opportunity", dismiss["opportunity_key"], "--run", dismiss["run_id"],
            ]),
        }
    inspect, triage, dismiss = (hint["actions"][name] for name in ("inspect", "triage", "dismiss"))
    runs = [arg for run in inspect["run_ids"] for arg in ("--run", run)]
    directory = "incident-" + canonical_sha256([hint["cluster_key"], inspect])[:16]
    return {**hint,
            "inspect_command": shlex.join([*command, "exp", "inspect", "--project", inspect["project"], *runs,
                                           "--milestone", inspect["milestone"], "--out", directory]),
            "triage_command": shlex.join([*command, "exp", "triage", "--packet", f"{directory}/incident-packet.json",
                                          "--project", triage["project"]]),
            "dismiss_command": shlex.join([*command, "exp", "dismiss", "--project", dismiss["project"],
                                           "--cluster", dismiss["cluster_key"], "--run", dismiss["run_id"]])}


def _decision(doc, home):
    result = dict(doc)
    if activation := doc.get("activation"):
        guidance = dict(activation)
        prefix = ["ergora", "--home", str(home)] if home is not None else ["ergora"]
        commands = {"workflow": ["workflow", "import"], "agent": ["workflow", "agents", "import"],
                    "skill": ["project", "skill", "import", doc["project"]]}
        guidance["commands"] = [shlex.join([*prefix, *commands[item["kind"]], item["source"]])
                                for item in guidance.pop("imports")]
        result["activation"] = guidance
    if triage := doc.get("triage"):
        role = triage["triage_skill_role"]
        result["triage"] = {k: v for k, v in triage.items() if k != "triage_skill_role"}
        result["triage"]["skill"] = {"rsi_triage": "ergora-rsi-triage"}[role]
    if builder := doc.get("builder"):
        preset = {"code_repair": "dev-loop", "template_evolution": "template-forge"}[builder["builder_kind"]]
        mode = {"staged_no_advance": "--no-advance"}[builder["execution_mode"]]
        result["builder"] = {"preset": preset, "args": [mode],
                             "auto_accept": builder["auto_accept"], "final_accept": builder["final_accept"],
                             "acceptance_isolation": builder["isolation"], "acceptance_args_required": True,
                             "acceptance_isolation_args": ["--acceptance-isolation", builder["isolation"]]}
    return result


def _render(result, home):
    if hint := result.get("rsi_advisory"):
        result = {**result, "rsi_advisory": render_advisory(hint, home=home)}
    if "decisions" in result:
        result = {**result, "decisions": [_decision(doc, home) for doc in result["decisions"]]}
        if len(canonical_json_bytes(result)) >= MAX_OUTPUT_BYTES:
            return incident_clusters.bounded_lists(result)
    rendered = _decision(result, home)
    if prospective := rendered.pop("prospective_ledger", None):
        remaining = MAX_OUTPUT_BYTES - len(canonical_json_bytes(rendered)) - 32
        empty = {"cohorts": [], "truncated": True}
        rendered["prospective_ledger"] = (
            incident_clusters.bounded_lists(prospective, remaining)
            if remaining > len(canonical_json_bytes(empty))
            else empty
        )
    return rendered


def _parse_compare_arms(specs: list[str]) -> dict[str, Path]:
    arms: dict[str, Path] = {}
    for spec in specs:
        role, sep, raw_path = spec.partition("=")
        role = role.strip()
        raw_path = raw_path.strip()
        if not sep or not role or not raw_path:
            raise ValueError("--arm requires ROLE=DIR (e.g. --arm incumbent=/path/to/arm)")
        if role in arms:
            raise ValueError(f"Duplicate --arm role: {role}")
        arms[role] = Path(raw_path)
    return arms


def _validate_archive_out_path(path: Path) -> Path:
    if ".." in path.parts or (path.anchor and not path.is_absolute()) or not path.name:
        raise ValueError("Archive output path requires a complete path without traversal segments")
    absolute = path.absolute()
    for ancestor in (*reversed(absolute.parents), absolute):
        if os.path.lexists(ancestor) and assets.is_link(ancestor):
            raise ValueError("Archive output path cannot traverse or target a symbolic link")
    if os.path.lexists(absolute):
        raise ValueError("Archive output already exists. Choose a new file")
    return absolute


def _write_exclusive_archive(path: Path, encoded: bytes) -> None:
    absolute = _validate_archive_out_path(path)
    with assets.fixed_directory(absolute.parent, "Archive output", create=True) as fd:
        try:
            if fd is None:
                assets.write_atomic_bytes(absolute, encoded, mode=0o600, exclusive=True)
            else:
                assets.write_exclusive_bytes_at(fd, absolute.name, encoded)
        except FileExistsError:
            raise ValueError("Archive output already exists. Choose a new file") from None


def _write_receipt(path, encoded):
    with assets.fixed_directory(path.parent, "Receipt output", create=True) as fd:
        try:
            if fd is None:
                assets.write_atomic_bytes(path, encoded, exclusive=True)
            else:
                assets.write_exclusive_bytes_at(fd, path.name, encoded)
        except FileExistsError:
            with assets.without_publication_recovery():
                if read_regular_bytes(path, max_bytes=MAX_OUTPUT_BYTES, reject_symlink_ancestors=True) != encoded:
                    raise ValueError("Receipt output already exists with different content") from None


def _validate_scaffold_out_dir(path: Path) -> Path:
    if ".." in path.parts or (path.anchor and not path.is_absolute()) or not path.name:
        raise ValueError("Scaffold output directory requires a complete path without traversal segments")
    absolute = path.absolute()
    for ancestor in (*reversed(absolute.parents), absolute):
        if os.path.lexists(ancestor) and assets.is_link(ancestor):
            raise ValueError("Scaffold output directory cannot traverse or target a symbolic link")
    if os.path.lexists(absolute):
        raise ValueError("Scaffold output directory already exists. Choose a new directory")
    return absolute


def _write_scaffold_dir(path: Path, scaffold: dict) -> None:
    absolute = _validate_scaffold_out_dir(path)
    files = (
        ("forge_task.md", str(scaffold["forge_task_brief"]).encode("utf-8")),
        (
            "comparison_manifest_template.json",
            (json.dumps(scaffold["comparison_manifest_template"], indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"),
        ),
        (
            "scaffold.json",
            (json.dumps(scaffold, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"),
        ),
    )
    staging_name = assets.make_publish_temp_name(absolute.name)
    staging_path = absolute.parent / staging_name
    try:
        with assets.fixed_directory(absolute.parent, "Scaffold output", create=True) as parent_fd:
            if parent_fd is None:
                staging_path.mkdir(mode=0o700, exist_ok=False)
                try:
                    for name, data in files:
                        assets.write_atomic_bytes(staging_path / name, data, mode=0o600, exclusive=True)
                    try:
                        assets.rename_exclusive(staging_path, absolute)
                    except FileExistsError:
                        raise ValueError("Scaffold output directory already exists. Choose a new directory") from None
                except BaseException:
                    shutil.rmtree(staging_path, ignore_errors=True)
                    raise
                return
            os.mkdir(staging_name, mode=0o700, dir_fd=parent_fd)
            published = False
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
            try:
                dir_fd = os.open(staging_name, flags, dir_fd=parent_fd)
                try:
                    for name, data in files:
                        assets.write_exclusive_bytes_at(dir_fd, name, data)
                    with suppress(OSError):
                        os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
                try:
                    assets.rename_exclusive(Path(staging_name), Path(absolute.name), dir_fd=parent_fd)
                except FileExistsError:
                    raise ValueError("Scaffold output directory already exists. Choose a new directory") from None
                published = True
                with suppress(OSError):
                    assets.fsync_directory(absolute.parent)
            finally:
                if not published:
                    with suppress(OSError):
                        cleanup_fd = os.open(staging_name, flags, dir_fd=parent_fd)
                        try:
                            for name, _ in files:
                                with suppress(OSError):
                                    os.unlink(name, dir_fd=cleanup_fd)
                        finally:
                            os.close(cleanup_fd)
                    with suppress(OSError):
                        os.rmdir(staging_name, dir_fd=parent_fd)
    except OSError as error:
        raise ValueError(f"Cannot write scaffold output directory: {error}") from error


def handle_exp(args):
    state = State(args.home, read_only=args.operation not in _WRITES, existing_only=True)
    try:
        result = _render(_ACTIONS[args.operation](state, **_options(args)), state.root if args.home is not None else None)
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"Invalid experiment document: {error}") from error
    except sqlite3.Error as error:
        raise ValueError(f"Cannot access experiment evidence: {error}") from error
    if args.operation == "scaffold-forge" and args.out is not None:
        _write_scaffold_dir(args.out, result)
    output = b"" if args.json or args.operation in _RECEIPTS else yaml.safe_dump(result, allow_unicode=True, sort_keys=False).encode("utf-8")
    if not output or len(output) > MAX_OUTPUT_BYTES:
        encoded = canonical_json_bytes(result)
        if args.operation in _RECEIPTS and args.out is not None:
            _write_receipt(args.out, encoded)
        output = encoded + b"\n"
    emit_utf8(output)
    if args.operation == "show" and not args.json:
        maybe_emit_advisory(state, result)
    return int(args.operation == "adopt" and args.strict and result["status"] in {"rejected", "inconclusive"})


def maybe_emit_advisory(state, run, *, stream=None) -> dict | None:
    """A failed advisory lookup or unavailable stderr cannot change a run's outcome."""
    with suppress(Exception):
        if run.get("status") in {"running", "stopping"}:
            return None
        hint = (run["rsi_advisory"] if "rsi_advisory" in run else
                experience.advisory_hint(state, run["run_id"], project=run.get("project")))
        if hint:
            if hint.get("kind") == "opportunity":
                if "opportunities_command" not in hint:
                    hint = render_advisory(hint, home=state.root if state.root != resolve_home() else None)
                print(
                    f"RSI Positive Opportunity — {hint['summary']} ({hint['opportunity_key'][:12]})\n"
                    f"  {hint['opportunities_command']}\n"
                    f"  {hint['dismiss_command']}",
                    file=stream if stream is not None else sys.stderr,
                )
            else:
                if "inspect_command" not in hint:
                    hint = render_advisory(hint, home=state.root if state.root != resolve_home() else None)
                print(f"RSI Advisory Hint — {hint['summary']} (cluster {hint['cluster_key']})\n"
                      "Inspect this failure and investigate a fix?\n"
                      f"  {hint['inspect_command']}\n"
                      f"  {hint['triage_command']}\n"
                      f"  {hint['dismiss_command']}", file=stream if stream is not None else sys.stderr)
        return hint
    return None
