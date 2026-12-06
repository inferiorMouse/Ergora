from __future__ import annotations

import argparse
import errno
import json
import os
import signal
import stat
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any, cast

import ergora.agents.backends as agent_backends
import ergora.agents.invocation as agents
import ergora.agents.runs as agent_runs
import ergora.configuration.projects as projects
import ergora.configuration.registrations as registrations
import ergora.configuration.routing as model_routing
import ergora.definitions.agents as agent_definitions
import ergora.definitions.bundles as definition_bundles
import ergora.definitions.packages as workflow_packages
import ergora.definitions.skills as skill_assets
import ergora.definitions.workflows as workflow_definitions
import ergora.improvement.evaluation as evaluation
import ergora.improvement.kernel as kernel
import ergora.improvement.memory as memory
import ergora.improvement.research as research
import ergora.improvement.skill_adoption as skills
import ergora.interfaces.autopilot_cli as autopilot_cli
import ergora.interfaces.cluster_cli as cluster_cli
import ergora.interfaces.ui_cli as ui_cli
import ergora.issues.application as issues
import ergora.issues.writebacks as issue_writebacks
import ergora.operations.services as services
import ergora.operations.tools as tools
from ergora import __version__
from ergora.agents import check_operations
from ergora.configuration import role_contracts
from ergora.configuration import validation as contracts
from ergora.interfaces.command_completion import CommandCompletionError, resolve_command_argv
from ergora.storage.state import State, resolve_home


def _definition_edit_parsers(operations, *, workflow=False) -> None:
    revision = operations.add_parser("revise", help="Derive an immutable version from a pinned complete package")
    revision.add_argument("id")
    revision.add_argument("version", help="Exact base version")
    revision.add_argument("--base-digest", required=True)
    revision.add_argument("--document", type=Path, required=True, help="Complete new standard definition document")
    revision.add_argument("--format", choices=("json", "yaml"), default="json", help="Document representation; stored packages remain JSON")
    revision.add_argument("--check", action="store_true", help="Validate without publishing a version")
    revision.add_argument("--resources", type=Path, help="Local changes.json and files/<package path> directory")
    revision.add_argument("--preview-resources", action="store_true", help="Suggest resource hashes and candidate identity without publishing")
    revision.add_argument("--accept-candidate", type=Path, help="Saved resource preview response explicitly accepted for this candidate")
    if workflow:
        revision.add_argument("--impact", type=Path, help="Measure this draft against explicit root references and grants in JSON")
    file = operations.add_parser("file", help="Read a bounded byte window of a pinned package file")
    file.add_argument("id")
    file.add_argument("version")
    file.add_argument("path")
    file.add_argument("--base-digest", required=True)
    file.add_argument("--offset", type=int, default=0)
    file.add_argument("--limit", type=int, default=65_536)


def _definition_revision_options(args) -> dict:
    accepted = None
    if args.accept_candidate:
        response = definition_bundles.read_json(args.accept_candidate)
        if not isinstance(response, dict) or not isinstance(response.get("candidate"), dict):
            raise ValueError("--accept-candidate requires a saved resource preview response with candidate")
        accepted = response["candidate"]
    return {"definition": definition_bundles.convert_document(
                args.document.read_text(encoding="utf-8-sig"), args.format)["definition"],
            "publish": not (args.check or args.preview_resources), "preview_resources": args.preview_resources,
            "resource_changes": definition_bundles.resource_changes_from_directory(args.resources) if args.resources else None,
            "accepted_candidate": accepted}


def _register_review_request_parsers(operations) -> None:
    for name in ("prepare-input", "verify-input"):
        operation = operations.add_parser(name, help="Bind a complete review source to one original read-only leaf input")
        operation.add_argument("source", type=Path)
        operation.add_argument("--source-kind", choices=("local", "external"), required=True)
        operation.add_argument("--source-sha256", required=True)
        operation.add_argument("--manifest-digest", required=True)
        if name == "prepare-input":
            operation.add_argument("--manifest", type=Path, required=True)
            operation.add_argument("--instance", required=True)
            operation.add_argument("--max-prompt-bytes", type=int, required=True)
            operation.add_argument("--directory", type=Path, required=True)
        else:
            operation.add_argument("--input", type=Path, required=True)
            operation.add_argument("--input-digest", required=True)
    graph_task = operations.add_parser("prepare-graph-task", help="Prepare exact local review task data for a gated graph")
    graph_task.add_argument("source", type=Path)
    graph_task.add_argument("--source-sha256", required=True)
    graph_task.add_argument("--manifest", type=Path, required=True)
    graph_task.add_argument("--manifest-digest", required=True)
    finding = operations.add_parser("prepare-finding", help="Prepare a read-only input for one exact original review finding")
    finding.add_argument("project")
    finding.add_argument("source", type=Path)
    finding.add_argument("--source-kind", choices=("local", "external"), required=True)
    finding.add_argument("--source-sha256", required=True)
    finding.add_argument("--manifest", type=Path, required=True)
    finding.add_argument("--manifest-digest", required=True)
    finding.add_argument("--finding", type=Path, required=True, help="JSON selector for one original review response span")
    finding.add_argument("--validator-manifest", type=Path, required=True)
    finding.add_argument("--validator-manifest-digest", required=True)
    finding.add_argument("--max-prompt-bytes", type=int, required=True)
    finding.add_argument("--directory", type=Path, required=True)
    finding.add_argument("--max-result-bytes", type=int, default=8_388_608)
    for name in ("verify", "read"):
        operation = operations.add_parser(name, help="Offline integrity check; does not authenticate Git origin or checks")
        operation.add_argument("directory", type=Path)
        operation.add_argument("--sha256", help="Independently obtained packet.json SHA256")
    reporting = operations.add_parser("report", help="Read every declared reviewer against explicit source, manifest and original run IDs")
    reporting.add_argument("project")
    reporting.add_argument("source", type=Path)
    reporting.add_argument("--source-kind", choices=("local", "external"), required=True)
    reporting.add_argument("--source-sha256", required=True)
    reporting.add_argument("--manifest", type=Path, required=True)
    reporting.add_argument("--manifest-digest", required=True)
    reporting.add_argument("--runs", type=Path, required=True, help="JSON object mapping exact instance paths to original run IDs; omitted members stay incomplete")
    reporting.add_argument("--finding-validation", type=Path, help="JSON selection of one finding and its original validation run")
    reporting.add_argument("--max-result-bytes", type=int, default=8_388_608)
    reporting.add_argument("--format", choices=("json", "markdown"), default="json")


def _register_review_parser(commands) -> None:
    review = commands.add_parser("review", help="Collect review material and report original runs")
    operations = review.add_subparsers(dest="operation", required=True)
    preparing = operations.add_parser("prepare", help="Read full local Git objects; never checkout, fetch or execute target code")
    preparing.add_argument("repository", type=Path)
    preparing.add_argument("--repository-id", required=True, help="Operator-asserted repository identity; not authenticated")
    preparing.add_argument("--base", required=True, help="Full target commit ID")
    preparing.add_argument("--head", required=True, help="Full candidate commit ID")
    preparing.add_argument("--comparison", choices=("merge-base", "base"), default="merge-base")
    preparing.add_argument("--requirements", type=Path, required=True)
    preparing.add_argument("--context", action="append", default=[], help="Exact repository-relative caller/config file; repeatable")
    preparing.add_argument("--evidence", action="append", type=Path, default=[], help="Operator-supplied UTF-8 check output; repeatable, not trusted automatically")
    preparing.add_argument("--max-source-bytes", type=int, default=1_000_000, help="Full Git material limit, up to 10000000; no truncation")
    preparing.add_argument("--directory", type=Path, required=True, help="New directory; never overwrites an existing packet")
    collecting = operations.add_parser("collect", help="Read one same-repository PR/MR and local exact objects; provider GET only")
    collecting.add_argument("repository", type=Path)
    collecting.add_argument("--binding", type=Path, required=True, help="GitHub/GitLab binding JSON; credentials only through token_env")
    collecting.add_argument("--number", required=True, help="Repository PR number or project MR iid")
    collecting.add_argument("--requirements", type=Path, required=True)
    collecting.add_argument("--context", action="append", default=[], help="Exact repository-relative caller/config file; repeatable")
    collecting.add_argument("--evidence", action="append", type=Path, default=[], help="Operator-supplied UTF-8 checks; repeatable, unverified")
    collecting.add_argument("--max-source-bytes", type=int, default=1_000_000, help="Complete Git material limit, up to 10000000")
    collecting.add_argument("--directory", type=Path, required=True, help="New source directory; never replaces an existing one")
    source_read = operations.add_parser("read-source", help="Read and verify a complete saved PR/MR source offline")
    source_read.add_argument("directory", type=Path)
    source_read.add_argument("--sha256", help="Independently obtained source.json SHA256")
    hotspots = operations.add_parser("hotspots", help="List changed Python branch hotspots in a review packet")
    hotspots.add_argument("directory", type=Path)
    hotspots.add_argument("--sha256", help="Expected review packet SHA-256")
    _register_review_request_parsers(operations)


def _register_retrospective_document_parsers(operations) -> None:
    document = operations.add_parser("prepare-document", help="Freeze an explicit correction and one existing project Markdown document")
    document.add_argument("project")
    document.add_argument("--document", required=True, help="Exact project-relative existing Markdown path")
    document.add_argument("--correction", type=Path, required=True, help="Complete operator-submitted UTF-8 correction")
    document.add_argument("--source", required=True, help="Source description; imported text is not authenticated human consent")
    document.add_argument("--revision", type=int, required=True)
    document.add_argument("--manifest", type=Path, required=True)
    document.add_argument("--instance", required=True)
    document.add_argument("--directory", type=Path, required=True)
    document.add_argument("--max-prompt-bytes", type=int, required=True)
    document.add_argument("--max-material-bytes", type=int, default=1_048_576)
    document.add_argument("--parent-preview", type=Path, help="Original preview when editing or superseding a prior proposal")
    for name in ("check-document", "preview-document"):
        document = operations.add_parser(name, help="Inspect full document diff offline" if name == "check-document" else
                                         "Seal one exact candidate at its original control authority; no document write")
        if name == "preview-document":
            document.add_argument("project")
            document.add_argument("--revision", type=int, required=True)
        document.add_argument("input", type=Path)
        document.add_argument("result", type=Path)
        document.add_argument("--input-digest", required=True)
        document.add_argument("--result-sha256", required=True)
    for name in ("apply-document", "withdraw-document", "document-status"):
        document = operations.add_parser(name, help="Use the original authority-owned document candidate; never recreate a missing slot")
        document.add_argument("project")
        document.add_argument("preview", type=Path, help="Saved complete sealed preview")
        if name == "withdraw-document":
            document.add_argument("--reason", required=True)
        if name == "apply-document":
            document.add_argument("--revision", type=int, required=True)
            document.add_argument("--candidate-digest", required=True)
            document.add_argument("--base-sha256", required=True)
            document.add_argument("--scope-sha256", required=True)
            document.add_argument("--confirm", action="store_true", help="Explicit decision for these exact bytes/scope; not general task agreement")


def _register_handoff_parser(commands) -> None:
    handoff = commands.add_parser("handoff", help="Verify or read a portable Job handoff ZIP")
    operations = handoff.add_subparsers(dest="operation", required=True)
    for name in ("verify", "read"):
        operation = operations.add_parser(name)
        operation.add_argument("path", type=Path, help="Job handoff ZIP file")
        operation.add_argument("--sha256", help="Independently obtained whole-packet SHA256")
        if name == "read":
            operation.add_argument("--selection", type=Path, help="JSON array of exact job_id/name pairs; omitted reads the complete index")


def _register_retrospective_parser(commands) -> None:
    retrospective = commands.add_parser("retrospective", help="Propose or apply project improvements")
    operations = retrospective.add_subparsers(dest="operation", required=True)
    _register_retrospective_document_parsers(operations)
    observe = operations.add_parser("observe", help="Request one bounded post-run workflow hypothesis")
    observe.epilog = (
        "Supply a workflow-replay JSON suite with workflow, editable_text, optional_nodes, replay_endpoint, "
        "max_leaf_tokens, evaluator_sha256 (installed evaluation.py), score_tolerance, latency_tolerance_seconds "
        "and cases. Each train, validation and holdout case declares id, split, lineage, input {repo, task}, "
        "required outputs and quality outputs as exact JSON values keyed by workflow output port. "
        "For job tools, case.tool_receipts maps every tool instance path to its original successful attempt ID. "
        "Include the original job request at its declared input.ports entry. Replay reads the frozen output. "
        "A winning run-local benchmark selection is recorded as replay_selection with its manifest path and digest. "
        "The service enforces max_total_tokens including input and output, and returns independently metered tokens."
    )
    observe.add_argument("project")
    observe.add_argument("--run", required=True)
    observe.add_argument("--snapshot", required=True, help="Exact root workflow bundle digest from the frozen run")
    observe.add_argument("--suite", type=Path, required=True, help="Pinned workflow replay benchmark JSON")
    observe.add_argument("--endpoint", required=True, help="HTTPS service accepting JSON with max_total_tokens and timeout_seconds and returning {response,tokens}")
    observe.add_argument("--wall-share", type=float, required=True)
    observe.add_argument("--cost-share", type=float, required=True)
    verify = operations.add_parser("verify", help="Replay both workflows and select the next immutable version")
    verify.add_argument("project")
    verify.add_argument("--proposal", required=True)
    verify.add_argument("--suite", type=Path, required=True)
    verify.add_argument("--expected-best", help="Require this incumbent digest before replay and selection")
    ablate = operations.add_parser("ablate", help="Grade a pinned paired replay archive offline")
    ablate.add_argument("--suite", type=Path, required=True)
    ablate.add_argument("--archive", type=Path, required=True)
    ablate.add_argument("--archive-sha256", required=True)
    for name in ("prepare", "prepare-memory", "prepare-workflow"):
        preparing = operations.add_parser(name, help="Freeze complete evidence and the selected baseline for a proposal-producing leaf")
        preparing.add_argument("project")
        preparing.add_argument("packet", type=Path)
        preparing.add_argument("--selection", type=Path, required=True)
        preparing.add_argument("--packet-sha256", required=True)
        if name == "prepare":
            preparing.add_argument("--skill", required=True)
            preparing.add_argument("--digest", required=True)
            preparing.add_argument("--head-revision", type=int, required=True)
        elif name == "prepare-memory":
            target = preparing.add_mutually_exclusive_group(required=True)
            target.add_argument("--new-memory", action="store_true")
            target.add_argument("--memory-id")
            preparing.add_argument("--revision", type=int, default=0, help="Exact current memory revision; zero for explicit creation")
        else:
            preparing.add_argument("--target-manifest", type=Path, required=True)
            preparing.add_argument("--target-digest", required=True, help="Exact complete target manifest digest")
            preparing.add_argument("--next-version", required=True, help="Explicit new immutable root version")
        preparing.add_argument("--objective", type=Path, required=True)
        preparing.add_argument("--manifest", type=Path, required=True)
        preparing.add_argument("--instance", required=True)
        preparing.add_argument("--directory", type=Path, required=True)
        preparing.add_argument("--max-prompt-bytes", type=int, required=True)
    for name in ("check", "check-memory", "check-workflow"):
        checking = operations.add_parser(name, help="Check a structured result (up to 8 MiB) against its frozen input, offline")
        checking.add_argument("input", type=Path)
        checking.add_argument("result", type=Path)
        checking.add_argument("--result-sha256")
    for name in ("export", "export-memory", "export-workflow"):
        exporting = operations.add_parser(name, help="Explicitly save one checked complete candidate to a new directory; never adopt")
        exporting.add_argument("input", type=Path)
        exporting.add_argument("result", type=Path)
        exporting.add_argument("destination", type=Path)
        exporting.add_argument("--result-sha256", required=True)
        exporting.add_argument("--candidate-digest", required=True)


def _register_state_parser(commands) -> None:
    maintenance = commands.add_parser("state", help="Inspect, back up, verify or restore offline local state")
    operations = maintenance.add_subparsers(dest="operation", required=True)
    operations.add_parser("info")
    recovery_scope = operations.add_parser("recovery-scope", help="Inspect one stopped registered local task stack")
    recovery_scope.add_argument("project")
    recovery_scope.add_argument("--task", metavar="TASK", help="Read one original formal task's local submission")
    recovery_scope.add_argument("--expected", type=Path, metavar="FILE",
                                help="Compare restored paths with a trusted original recovery scope observation")
    for name in ("backup", "verify-backup", "restore"):
        operation = operations.add_parser(name)
        operation.add_argument("directory", type=Path)
        if name != "verify-backup":
            operation.add_argument("--offline", action="store_true", required=True,
                                   help="Confirm state writers and external work have stopped")


def _register_web_parser(commands) -> None:
    web = commands.add_parser("web", help="Open the Web console")
    web.add_argument("--port", type=int, default=8977)


def _add_original_evidence_argument(parser, help_text: str) -> None:
    parser.add_argument("--original-evidence", action="append", nargs=3, default=[],
                        metavar=("RUN_ID", "INPUT_SHA256", "RESULT_SHA256"), help=help_text)


def _register_composition_execution_parsers(operations) -> None:
    from_manifest = operations.add_parser("prepare-from-manifest", help="Prepare an independent leaf input from a verified static package")
    from_manifest.add_argument("manifest", type=Path)
    from_manifest.add_argument("instance", help="Exact Agent leaf path from the static composition")
    from_manifest.add_argument(
        "--task",
        type=Path,
        metavar="FILE",
        required=True,
        help="Path to operator-supplied UTF-8 task file; workflow ports remain unexecuted",
    )
    from_manifest.add_argument("--directory", type=Path, required=True, help="New complete input bundle directory")
    from_manifest.add_argument("--max-prompt-bytes", type=int, required=True, help="Complete user prompt limit; not a model token guarantee")
    _add_original_evidence_argument(from_manifest, "Freeze an exact original result reference for this reviewer (repeatable)")
    for name in ("check-input", "run-input"):
        operation = operations.add_parser(name, help="Check current leaf capabilities" if name == "check-input" else
                                         "Independent restricted leaf call; no workflow ports or formal approval")
        operation.add_argument("project")
        operation.add_argument("directory", type=Path)
        operation.add_argument("--input-digest", help="Require this complete input digest before admission")
        operation.add_argument("--mode", choices=("text-only", "readonly-tools", "task-mcp"), default="text-only")
        _add_original_evidence_argument(
            operation, "Select exact original results for an Antigravity readonly reviewer (repeatable). "
                       "For a frozen selection the arguments must match in order.")
        operation.add_argument("--backend", choices=sorted({tool for choices in agents.CHOICES.values() for tool in choices}),
                               help="Registered Agent backend; unsupported role/mode/configuration fails admission")
        operation.add_argument("--model")
        operation.add_argument("--effort", help="Reasoning effort level mapped to the backend's native effort field")
        operation.add_argument("--use-project-bindings", action="store_true",
                               help="Resolve the leaf backend/model from the project's bound role configuration")
        operation.add_argument("--routing-profile",
                               help="Resolve the leaf backend from a built-in routing profile (e.g. hybrid-gemini-codex)")
        operation.add_argument("--allow-provider-switch", action="store_true",
                               help="Explicitly authorize switching away from an agent's invocation_minimum backend/model (requires --backend-reason)")
        operation.add_argument("--backend-reason")
        operation.add_argument(
            "--codex-config",
            type=Path,
            help=(
                "Inference settings only (required for a custom model_provider because restricted Codex calls "
                "pass --ignore-user-config); native tool and permission settings are ignored"
            ),
        )
        if name == "run-input":
            operation.add_argument("--timeout", type=int, help="Maximum backend runtime in seconds")
            operation.add_argument("--inactivity-timeout", type=int, help=(
                "Seconds without backend output "
                f"(default: {agent_runs.DEFAULT_LEAF_INACTIVITY_TIMEOUT} when neither limit is set)"))
    graph = operations.add_parser("run", help="Start a frozen workflow")
    graph.add_argument("project")
    graph.add_argument("manifest", type=Path)
    graph.add_argument("--manifest-digest", required=True)
    graph.add_argument("--inputs", type=Path, required=True, help="JSON object of the exact root input port values")
    graph.add_argument("--directory", type=Path, required=True, help="New directory for the original graph run and receipts")
    graph.add_argument("--max-prompt-bytes", type=int, required=True)
    graph.add_argument("--mode", choices=("text-only", "readonly-tools"), default="text-only",
                       help="Leaf execution mode for read-only workflow nodes")
    graph.add_argument("--timeout", type=int, default=300, help="Overall graph deadline in seconds")
    graph.add_argument(
        "--codex-config",
        type=Path,
        help=(
            "Inference settings only (required for a custom model_provider because restricted Codex calls "
            "pass --ignore-user-config); native tool and permission settings are ignored"
        ),
    )
    graph.add_argument("--use-project-bindings", action="store_true",
                       help="Resolve each workflow leaf from the project's bound role configuration")
    graph.add_argument("--routing-profile",
                       help="Resolve workflow leaves from a built-in routing profile (e.g. hybrid-gemini-codex)")
    graph.add_argument("--backend-overrides", type=Path,
                       help="JSON mapping leaf path, role:<role>, or * to a backend binding object")
    graph.add_argument("--allow-provider-switch", action="store_true",
                       help="Explicitly authorize cross-provider switching for leaves with invocation_minimum (requires --backend-reason)")
    graph.add_argument("--backend-reason", help="Explicit operator reason recorded for switched workflow leaves")
    graph.add_argument("--allow-tool", action="append", default=[], metavar="CAPABILITY",
                       help="Confirm execution of a registered tool capability")
    graph.add_argument("--recoverable", action="store_true", help="Keep original interruption recovery authority on Linux")
    graph.add_argument("--pause-before-route", metavar="INSTANCE", help="Pause a recoverable graph before one chosen follow-up")
    graph.add_argument("--packaging-consultation", action="store_true",
                       help="Validate one supervised packaging request and its original specialist reply")


def _register_graph_history_parser(commands) -> None:
    graph = commands.add_parser("graph", help="Inspect or recover a workflow run")
    operations = graph.add_subparsers(dest="operation", required=True, metavar="ACTION")
    receipts = operations.add_parser("receipts", help="Inspect original task graph receipts and their pinned history")
    receipts.add_argument("project")
    receipts.add_argument("selection")
    receipts.add_argument("--online", action="store_true", help="Authenticate the original Temporal execution and history")
    notice = operations.add_parser("recheck-notice", help="Authenticate a signed hint and reread the selected original job")
    notice.add_argument("project")
    notice.add_argument("selection")
    notice.add_argument("payload", type=Path)
    notice.add_argument("--signature", required=True)
    resume = operations.add_parser("recover", help="Resume the original recoverable workflow run")
    resume.add_argument("project")
    resume.add_argument("directory", type=Path)
    resume.add_argument("--manifest-digest", required=True)
    resume.add_argument("--route-checkpoint", metavar="SHA256", help="Exact original route checkpoint from run graph inspect")
    resume.add_argument("--route-action", choices=("follow-up", "finish", "select"),
                        help="Apply the recommendation, finish, or select a frozen Agent branch")
    resume.add_argument("--route-branch", metavar="INSTANCE", help="Exact frozen Agent instance for the select action")
    graph_inspection = operations.add_parser("inspect", help="Read the original workflow run and receipts")
    graph_inspection.add_argument("project")
    graph_inspection.add_argument("directory", type=Path)
    graph_inspection.add_argument("--manifest-digest", required=True)
    inspection = operations.add_parser("leaf", help="Read an original workflow leaf run")
    inspection.add_argument("project")
    inspection.add_argument("id")
    inspection.add_argument("--max-result-bytes", type=int, default=8_388_608, help="Complete result capacity; excess is reported without truncation")


def _register_composition_manifest_parsers(operations) -> None:
    for name in ("show", "export", "preview", "prepare", "prepare-manifest", "freeze-manifest"):
        operation = operations.add_parser(name)
        operation.add_argument("id")
        operation.add_argument("version")
        if name == "show":
            operation.add_argument("--material", action="store_true")
        elif name == "export":
            operation.add_argument("directory", type=Path)
        else:
            operation.add_argument("--grant", type=Path, required=True, help="Explicit JSON preview permissions and global limits")
            if name == "preview":
                operation.add_argument("--admission", type=Path, help="Exact selected execution route and its input bindings JSON")
            elif name == "prepare":
                operation.add_argument("instance", help="Exact Agent leaf path from composition preview")
                operation.add_argument(
                    "--task",
                    type=Path,
                    metavar="FILE",
                    required=True,
                    help="Path to operator-supplied UTF-8 task file; does not execute workflow ports",
                )
                operation.add_argument("--directory", type=Path, required=True, help="New complete input bundle directory")
                operation.add_argument("--max-prompt-bytes", type=int, required=True, help="Complete user prompt limit; not a model token guarantee")
                _add_original_evidence_argument(operation, "Freeze an exact original result reference for this reviewer (repeatable)")
            elif name == "prepare-manifest":
                operation.add_argument("--directory", type=Path, required=True, help="New complete static composition directory")
            elif name == "freeze-manifest":
                operation.add_argument("--preview-sha256", required=True, help="Accepted exact preview; persists a complete package in the control directory")
    frozen = operations.add_parser("show-manifest", help="Verify an original saved package by preview SHA256; no live admission")
    frozen.add_argument("preview_sha256")
    frozen.add_argument("--material", action="store_true")
    for name in ("verify-input", "verify-manifest"):
        operation = operations.add_parser(name)
        operation.add_argument("directory", type=Path)
        operation.add_argument("--material", action="store_true")


def _register_composition_parser(commands) -> None:
    workflow = commands.add_parser("workflow", help="Manage templates and start workflows")
    workflow.set_defaults(command="workflow")
    operations = workflow.add_subparsers(dest="operation", required=True, metavar="ACTION")
    autopilot_cli.register_autopilot_parser(operations)
    _register_agent_definition_parsers(operations)
    _definition_edit_parsers(operations, workflow=True)
    revision_plan = operations.add_parser("plan-revisions", help="Prepare exact parent drafts from published replacements")
    revision_plan.add_argument("selection", type=Path, help="Pinned roots, published replacements and next versions in JSON")
    operations.add_parser("presets", help="List bundled domain recipes and their actual execution scope")
    preset = operations.add_parser("install-preset", help="Install a bundled workflow recipe")
    preset.add_argument("id", help="Recipe ID from workflow presets")
    lock = operations.add_parser("lock", help="Write exact workflow dependencies")
    lock.add_argument("id", nargs="?", help="Installed Workflow ID")
    lock.add_argument("version", nargs="?", help="Exact Workflow version")
    lock.add_argument("--grant", type=Path, help="JSON preview grant for an installed Workflow")
    lock.add_argument("--preset", help="Bundled Workflow preset")
    lock.add_argument("-o", "--output", type=Path, required=True, help="Dependency lock file")
    sync = operations.add_parser("sync", help="Install locked workflow dependencies from local packages")
    sync.add_argument("lockfile", type=Path)
    sync.add_argument("--source", type=Path, help="Complete local composition manifest directory or ZIP")
    sync.add_argument("--check", action="store_true", help="Check availability before installation")
    for name in ("check", "import"):
        operation = operations.add_parser(name)
        operation.add_argument("directory", type=Path)
        if name == "check":
            operation.add_argument("--material", action="store_true")
    operations.add_parser("list", help="List installed workflow definitions")
    _register_composition_manifest_parsers(operations)
    _register_composition_execution_parsers(operations)


def _register_project_parser(commands) -> None:
    project = commands.add_parser("project", help="Manage project settings and resources")
    project.set_defaults(command="project")
    operations = project.add_subparsers(dest="operation", required=True, metavar="ACTION")
    for register in (_register_issue_parser, _register_memory_parser, _register_skill_parser, _register_research_parser):
        register(operations)
    create = operations.add_parser("add", help="Register a Git repository")
    create.add_argument("id")
    create.add_argument("--repo", type=Path, required=True)
    operations.add_parser("list", help="List projects")
    show = operations.add_parser("show", help="Show project settings")
    show.add_argument("id")
    configuration = operations.add_parser("config", help="Show effective bindings, sources and project revision")
    configuration.add_argument("id")
    suggestions = operations.add_parser("correction-suggestions", help="Set suggestions for new native sessions; changes the project revision")
    suggestions.add_argument("id")
    suggestions.add_argument("--enabled", choices=("true", "false"), required=True)
    suggestions.add_argument("--revision", type=int, required=True)
    registration = operations.add_parser("register", help="Register a complete project and publish reference configuration")
    registration.add_argument("definition", type=Path)
    registration.add_argument("--revision", type=int, required=True, help="0 for a new project, otherwise its current revision")
    registration = operations.add_parser("registration", help="Inspect publication and file consistency")
    registration.add_argument("id")
    registration = operations.add_parser("resume-registration", help="Resume the saved publication intent")
    registration.add_argument("id")
    registration.add_argument("--revision", type=int, required=True)
    importing = operations.add_parser("import-reference", help="Preview legacy adoption; applying requires the preview digest")
    importing.add_argument("specification", type=Path)
    importing.add_argument("--revision", type=int, required=True)
    importing.add_argument("--apply", action="store_true")
    importing.add_argument("--preview-sha256", help="Required with --apply; from the reviewed dry-run")
    bind = operations.add_parser("bind")
    bind.add_argument("id")
    bind.add_argument("layer")
    bind.add_argument("--binding", type=Path, required=True, help="JSON tool binding")
    bind.add_argument("--revision", type=int, required=True)
    role_matrix = operations.add_parser("role-bindings", help="Inspect agent role backend/model matrix and routing profiles")
    role_matrix.add_argument("id")
    role_matrix.add_argument("--template", choices=role_contracts.TEMPLATES,
                             help="Optional template filter (repository-governance, large-change, training-optimization)")
    bind_roles = operations.add_parser("bind-roles", help="Preview or atomically switch multiple agent role backends and models")
    bind_roles.add_argument("id")
    bind_roles.add_argument("--profile", help="Built-in routing profile (e.g. hybrid-gemini-codex, all-gemini, all-claude, all-codex)")
    bind_roles.add_argument("--template", choices=role_contracts.TEMPLATES,
                            help="Limit profile or tool overrides to roles used by one template")
    bind_roles.add_argument("--set", dest="role_specs", action="append", default=[], metavar="ROLE=TOOL[:MODEL[:EFFORT]]",
                            help="Explicit per-role override (repeatable)")
    bind_roles.add_argument("--bindings-file", type=Path, help="JSON object mapping agent role names to binding objects")
    bind_roles.add_argument("--tool-model", dest="tool_models", action="append", default=[], metavar="TOOL=MODEL",
                            help="Apply a model ID to every updated role using TOOL (repeatable)")
    bind_roles.add_argument("--tool-effort", dest="tool_efforts", action="append", default=[], metavar="TOOL=EFFORT",
                            help="Apply a reasoning effort level to every updated role using TOOL (repeatable)")
    bind_roles.add_argument("--revision", type=int, required=True)
    bind_roles.add_argument("--dry-run", action="store_true", help="Preview diff and preview_sha256 without modifying project state")
    bind_roles.add_argument("--preview-sha256", help="Optional exact preview_sha256 to verify before committing")


def _register_issue_writeback_parsers(operations) -> None:
    for name in ("writeback-prepare", "writeback-label-prepare"):
        writing = operations.add_parser(name, help={
            'writeback-prepare': 'Prepare a fixed comment for an exact exported v7 candidate; sends no comment',
            'writeback-label-prepare': 'Prepare one existing GitHub label by native ID; sends no mutation'}[name])
        writing.add_argument("project")
        writing.add_argument("task_id")
        writing.add_argument("--revision", type=int, required=True)
        writing.add_argument("--run-id", required=True)
        writing.add_argument("--candidate-sha", required=True)
        if name == 'writeback-label-prepare':
            writing.add_argument("--label-name", required=True)
    candidate = operations.add_parser("candidate-observe", help="Compare original exported content with current local and remote refs; read only")
    candidate.add_argument("project")
    candidate.add_argument("task_id")
    candidate.add_argument("--revision", type=int, required=True)
    candidate.add_argument("--run-id", required=True)
    candidate.add_argument("--candidate-sha", required=True)
    candidate.add_argument("--base-branch", required=True, help="Explicit remote base branch; never inferred from its current default")
    review = operations.add_parser("review-link", help="Save an explicit existing PR/MR as immutable candidate context; provider GET only")
    review.add_argument("project")
    review.add_argument("task_id")
    review.add_argument("--revision", type=int, required=True)
    review.add_argument("--run-id", required=True)
    review.add_argument("--candidate-sha", required=True)
    review.add_argument("--base-branch", required=True)
    review.add_argument("--review-number", required=True, help="Repository PR number or project MR iid, not a global ID or URL")
    review.add_argument("--reason", required=True)
    saved_review = operations.add_parser("review-link-show", help="Read saved candidate review context offline by content identity")
    saved_review.add_argument("project")
    saved_review.add_argument("sha256")
    for name in ("writeback-status", "writeback-send", "writeback-observe"):
        writing = operations.add_parser(name, help={
            'writeback-status': 'Read the saved writeback offline',
            'writeback-send': 'Confirm one saved intent; an existing attempt is never resent',
            'writeback-observe': 'Read one current resource or comment page without acknowledging an unknown attempt'}[name])
        writing.add_argument("project")
        writing.add_argument("intent_sha256")
        if name == 'writeback-send':
            writing.add_argument("--revision", type=int, required=True)
            writing.add_argument("--confirm", action="store_true", required=True)
        elif name == 'writeback-observe':
            writing.add_argument("--comment-id")
            writing.add_argument("--page", type=int, default=1)
            writing.add_argument("--cursor", help="Read one current label page using its opaque GraphQL cursor")


def _register_issue_parser(commands) -> None:
    issue = commands.add_parser("issue", help="Read tracker context and explicitly confirm candidate association comments")
    issue.set_defaults(command="issue")
    operations = issue.add_subparsers(dest="operation", required=True)
    show_issue = operations.add_parser("show", help="Read one GitHub number or GitLab iid using the selected tracker")
    show_issue.add_argument("project")
    show_issue.add_argument("issue_id")
    capture_issue = operations.add_parser("capture", help="Save a complete immutable issue context snapshot")
    capture_issue.add_argument("project")
    capture_issue.add_argument("issue_id")
    capture_issue.add_argument("--revision", type=int, required=True)
    saved_issue = operations.add_parser("snapshot", help="Read one complete saved snapshot offline")
    saved_issue.add_argument("project")
    saved_issue.add_argument("sha256")
    saved_issues = operations.add_parser("snapshots", help="List bounded saved snapshot metadata offline")
    saved_issues.add_argument("project")
    saved_issues.add_argument("--limit", type=int, default=50)
    saved_issues.add_argument("--after")
    link_issue = operations.add_parser("link-task", help="Associate context with an exact published creation; does not start execution")
    link_issue.add_argument("project")
    link_issue.add_argument("snapshot_sha256")
    link_issue.add_argument("task_id")
    link_issue.add_argument("--creation-sha256", required=True)
    link_issue.add_argument("--revision", type=int, required=True)
    link_issue.add_argument("--reason", required=True)
    issue_links = operations.add_parser("links", help="Read saved task context associations offline")
    issue_links.add_argument("project")
    issue_links.add_argument("--snapshot", dest="snapshot_sha256")
    issue_links.add_argument("--task", dest="task_id")
    issue_links.add_argument("--limit", type=int, default=50)
    issue_links.add_argument("--after")
    _register_issue_writeback_parsers(operations)


def _register_tools_parser(commands) -> None:
    tool = commands.add_parser("tools", help="Discover, check, and manage tools")
    tool.set_defaults(command="tools")
    operations = tool.add_subparsers(dest="operation", required=True, metavar="ACTION")
    show = operations.add_parser("show", help="Show a registered tool and its capabilities")
    show.add_argument("tool")
    _register_tool_operations(operations)
    cluster_cli.register_remote_github_parser(operations)
    operations.add_parser("list", help="List registered tools")
    operations.add_parser("profiles", help="Describe SDK installation combinations and their external requirements")
    operations.add_parser("routing-profiles", help="List built-in multi-agent backend/model routing profiles and model suggestions")
    doctor = operations.add_parser("check", help="Check tools for a project")
    doctor.add_argument("project")
    doctor.add_argument("--probe", action="store_true", help="Explicit local version/credential status and TCP probes; never calls a model")
    doctor.add_argument("--timeout", type=int, default=5, help="Total active probe budget in seconds (1–30)")


def _register_candidate_check_parser(commands) -> None:
    checks = commands.add_parser("candidate-check", help="Operate independent registered fixed checks")
    operations = checks.add_subparsers(dest="operation", required=True)
    check_candidate = operations.add_parser("authorize", help="Authorize one independent registered fixed check run")
    check_candidate.add_argument("project")
    check_candidate.add_argument("operation_id")
    check_candidate.add_argument("--request", type=Path, required=True)
    check_candidate.add_argument("--request-sha256", required=True, help="Digest of the exact confirmed request file")
    check_candidate.add_argument("--revision", type=int, required=True)
    check_candidate.add_argument("--confirm", action="store_true")
    for name in ("status", "stop"):
        operation = operations.add_parser(name)
        operation.add_argument("project")
        operation.add_argument("operation_id")
        operation.add_argument("--job-sha256", required=name == "stop")
        if name == "stop":
            operation.add_argument("--confirm", action="store_true")


    worker = operations.add_parser("worker", help="Process authorized candidate checks for a registered project")
    worker.add_argument("project")
    worker.add_argument("--request", type=Path)


def _register_services_parser(commands) -> None:
    service = commands.add_parser("services", help="Manage local services")
    operations = service.add_subparsers(dest="operation", required=True)
    status = operations.add_parser("status")
    status.add_argument("project")
    for name in ("start", "stop", "shutdown"):
        operation = operations.add_parser(name)
        operation.add_argument("project")
        if name != "shutdown":
            operation.add_argument("names", nargs="+", choices=services.NAMES)
        operation.add_argument("--revision", type=int, required=True)
        operation.add_argument("--timeout", type=int, default=30)
        if name != "start":
            operation.add_argument("--confirm", action="store_true", required=True)
    logs = operations.add_parser("logs")
    logs.add_argument("project")
    logs.add_argument("name", choices=services.NAMES)
    logs.add_argument("--offset", type=int, default=0)
    logs.add_argument("--bytes", type=int, default=8192)
    logs.add_argument("--stderr", action="store_true")


def _register_agent_definition_parsers(operations) -> None:
    definition = operations.add_parser("agents", help="Manage specialist definitions")
    definition.set_defaults(command="agent-definitions")
    definitions = definition.add_subparsers(dest="definition_operation", required=True)
    _definition_edit_parsers(definitions)
    for name in ("check", "import"):
        operation = definitions.add_parser(name)
        operation.add_argument("directory", type=Path)
        if name == "check":
            operation.add_argument("--material", action="store_true", help="Include full instruction, context and SKILL.md text")
    listing = definitions.add_parser("list")
    listing.add_argument("--role", help="Filter stored role labels, including roles no longer available for execution")
    listing.add_argument("--specialty")
    for name in ("show", "export"):
        operation = definitions.add_parser(name)
        operation.add_argument("id")
        operation.add_argument("version")
        if name == "export":
            operation.add_argument("directory", type=Path)
        else:
            operation.add_argument("--material", action="store_true")


def _register_agent_parser(commands) -> None:
    agent = commands.add_parser("agent", help="Run or resume an Agent")
    operations = agent.add_subparsers(dest="operation", required=True)
    run = operations.add_parser("run")
    run.add_argument("project")
    run.add_argument("role", choices=list(agents.ROLE_CAPABILITIES))
    run.add_argument("--prompt", type=Path, metavar="FILE", required=True, help="Path to UTF-8 prompt file")
    run.add_argument("--timeout", type=int, default=300)
    run.add_argument("--skill", action="append", help="Include the current adopted version of this skill")
    run.add_argument("--recall", help="Recall project memories with this query before invoking the tool")
    run.add_argument("--template", choices=role_contracts.TEMPLATES, help="Require the selected template role's structured artifacts (not formal acceptance)")
    run.add_argument("--session-intent", help="Save a native session under this stable intent; requires --revision")
    run.add_argument("--revision", type=int, help="Current project revision for a new persistent session")
    run.add_argument("--codex-config", type=Path, help="Trusted native configuration to freeze once when starting a session")
    run.add_argument("--active-fixed-check", type=Path,
                     help="Deliver one original fixed check on a newly owned read-only Codex App Server turn")
    for name in ("sessions", "session"):
        listing = operations.add_parser(name, help="Read original project sessions without invoking an Agent")
        listing.add_argument("project")
        if name == "session":
            listing.add_argument("id")
        else:
            listing.add_argument("--intent", help="Observe the exact original birth intent without invoking an Agent")
        listing.add_argument("--after", type=int, default=0)
        listing.add_argument("--limit", type=int, default=20)
    receipt = operations.add_parser("continuation-receipt", help="Read one original continuation without dispatching it")
    receipt.add_argument("project")
    receipt.add_argument("id")
    receipt.add_argument("--parent", required=True)
    receipt.add_argument("--intent", required=True)
    continuation = operations.add_parser("continue", help="Continue an exact project session with a new prompt")
    continuation.add_argument("project")
    continuation.add_argument("id")
    continuation.add_argument("--parent", required=True, help="Latest original run selected from session history")
    continuation.add_argument("--prompt", type=Path, metavar="FILE", required=True, help="Path to UTF-8 prompt file")
    continuation.add_argument("--revision", type=int, required=True)
    continuation.add_argument("--intent", required=True, help="Stable intent; a lost reply must be observed before any new work")
    continuation.add_argument("--timeout", type=int, default=300)
    continuation.add_argument("--wait-for-slot", action="store_true",
                              help="Wait for the original session slot within the turn timeout")
    stop = operations.add_parser("stop", help="Request stop of one exact session turn, then inspect its original record")
    stop.add_argument("project")
    stop.add_argument("id")
    stop.add_argument("--run", required=True)
    stop.add_argument("--intent", required=True)
    listing = operations.add_parser("runs")
    listing.add_argument("project")
    preview = operations.add_parser("output")
    preview.add_argument("project")
    preview.add_argument("id")
    preview.add_argument("--native-history", action="store_true", help="Read a page of saved native history without starting the backend")
    preview.add_argument("--history-offset", type=int, default=0, help="Byte offset returned by the previous history page")
    preview.add_argument("--history-limit", type=int, default=65536, help="UTF-8 byte window, 4–65536 bytes")
    preview.add_argument("--history-revision", help="Observation revision required after the first history page")


def _register_tool_operations(commands) -> None:
    native = commands.add_parser("native", help="Manage native tool runs")
    native.set_defaults(command="native-tool")
    native.add_argument("tool", metavar="TOOL")
    operations = native.add_subparsers(dest="operation", required=True, metavar="ACTION")
    for name in ("plan", "prepare", "list", "run", "status"):
        operation = operations.add_parser(name)
        operation.add_argument("project")
        if name in ("run", "status"):
            operation.add_argument("id")
        if name == "run":
            operation.add_argument("--reconcile-reason", help="Required to continue an uncertain native outcome after checking old jobs have stopped")
        if name != "list":
            operation.add_argument("--timeout", type=int, default=30 if name != "run" else 3600)


def _register_memory_parser(commands) -> None:
    memories = commands.add_parser("memory", help="Project memory and the explicit local shared case library")
    memories.set_defaults(command="memory")
    operations = memories.add_subparsers(dest="operation", required=True)
    for name in ("list", "catalog", "sync", "search", "save", "history", "delete", "restore"):
        operation = operations.add_parser(name)
        operation.add_argument("project")
        if name in ("history", "delete", "restore"):
            operation.add_argument("id")
        if name == "search":
            operation.add_argument("query")
            operation.add_argument("--limit", type=int, default=10)
        if name == "sync":
            operation.add_argument("--rebuild", action="store_true", help="Rewrite active projections after restoring a ReMe workspace")
        if name == "save":
            operation.add_argument("--text", type=Path, required=True)
            operation.add_argument("--source", required=True)
            operation.add_argument("--source-revision", required=True)
            operation.add_argument("--id")
            expiry = operation.add_mutually_exclusive_group()
            expiry.add_argument("--expires-at", default=argparse.SUPPRESS,
                                help="ISO 8601 timestamp with timezone; omitted corrections preserve the previous limit")
            expiry.add_argument("--no-expiry", dest="expires_at", action="store_const", const=None,
                                default=argparse.SUPPRESS, help="Explicitly remove an expiry limit")
        if name in ("save", "delete", "restore"):
            operation.add_argument("--revision", type=int, default=0 if name == "save" else None, required=name != "save")
        if name == "restore":
            operation.add_argument("--from-revision", type=int, required=True)
    shared = operations.add_parser("shared", help="Look up shared cases independently of project state")
    shared_operations = shared.add_subparsers(dest="shared_operation", required=True)
    search_cases = shared_operations.add_parser("search", help="Rank current shared cases by symptom or error")
    show_case = shared_operations.add_parser("show", help="Read one current shared case and verify a selection")
    publish_case = shared_operations.add_parser("publish", help="Publish one reviewed Markdown draft")
    for operation in (search_cases, show_case, publish_case):
        operation.add_argument("--library", required=True, type=Path, help="Explicit local shared library directory")
    for operation in (search_cases, show_case):
        operation.add_argument("--project", help="Project applicability label")
        operation.add_argument("--technology", help="Technology applicability label")
        operation.add_argument("--environment", help="Environment applicability label")
        operation.add_argument("--version", help="Exact applicable version")
    search_cases.add_argument("query")
    search_cases.add_argument("--limit", type=int, help="Maximum number of results (default: 5)")
    show_case.add_argument("id")
    show_case.add_argument("--revision", type=int, help="Revision returned by search, paired with --sha256")
    show_case.add_argument("--sha256", help="Markdown digest returned by search, paired with --revision")
    publish_case.add_argument("draft", type=Path)
    publish_case.add_argument("--expected-revision", type=int, required=True,
                              help="Current published revision, or zero to create a case")
    publish_case.add_argument("--sha256", required=True, help="SHA-256 of the reviewed Markdown draft")


def _register_skill_parser(commands) -> None:
    skill = commands.add_parser("skill", help="Import, evaluate, adopt and roll back Agent Skills")
    skill.set_defaults(command="skill")
    operations = skill.add_subparsers(dest="operation", required=True)
    for name in ("import", "list", "export", "adopt", "rollback"):
        operation = operations.add_parser(name)
        operation.add_argument("project")
        if name == "import":
            operation.add_argument("directory", type=Path)
            operation.add_argument("--hypothesis", default="Imported candidate")
        if name in ("export", "rollback"):
            if name == "rollback":
                operation.add_argument("name")
            operation.add_argument("digest")
        if name == "export":
            operation.add_argument("destination", type=Path)
        if name == "adopt":
            operation.add_argument("--baseline-run", required=True)
            operation.add_argument("--candidate-run", required=True)
        if name in ("adopt", "rollback"):
            operation.add_argument("--revision", type=int, required=True)
            operation.add_argument("--reason", required=True)


def _register_evaluation_parser(commands) -> None:
    evaluations = commands.add_parser("evaluation", help="Frozen inputs, trusted evaluators and evidence")
    operations = evaluations.add_subparsers(dest="operation", required=True)
    for name in ("register", "run", "list", "show", "compare"):
        operation = operations.add_parser(name)
        operation.add_argument("project")
        if name == "register":
            operation.add_argument("manifest", type=Path)
        if name == "run":
            operation.add_argument("digest")
            operation.add_argument("--suite", required=True)
        if name == "show":
            operation.add_argument("id")
        if name == "compare":
            operation.add_argument("baseline_run")
            operation.add_argument("candidate_run")


def _register_research_parser(commands) -> None:
    sources = commands.add_parser("research", help="Bounded source snapshots and proposal review")
    sources.set_defaults(command="research")
    operations = sources.add_subparsers(dest="operation", required=True)
    for name in ("run", "list", "show", "cancel", "proposal", "review"):
        operation = operations.add_parser(name)
        operation.add_argument("project")
        if name == "run":
            operation.add_argument("urls", nargs="+")
            operation.add_argument("--id")
        if name in ("show", "cancel", "proposal", "review"):
            operation.add_argument("id")
        if name == "review":
            operation.add_argument("--status", choices=["reviewed", "dismissed"], required=True)
            operation.add_argument("--revision", type=int, required=True)
            operation.add_argument("--reason", required=True)
        if name == "run":
            operation.add_argument("--max-bytes", type=int, default=1_000_000)
            operation.add_argument("--timeout", type=int, default=30)
            operation.add_argument("--allow-private", action="store_true")


def _register_gpu_pool_parser(commands) -> None:
    pool = commands.add_parser("gpu-pool", help="Manage local GPU leases")
    pool_operations = pool.add_subparsers(dest="operation", required=True)
    for name in ("inspect", "request", "cancel", "release", "reconcile", "close"):
        operation = pool_operations.add_parser(name)
        operation.add_argument("--config", required=True)
        if name == "inspect":
            operation.add_argument("--session-id", help="Inspect a lease in this original closed session")
        if name == "request":
            operation.add_argument("--request", required=True)
        if name == "cancel":
            operation.add_argument("--request-id", required=True)
            operation.add_argument("--origin", required=True)
        if name in ("inspect", "release", "reconcile"):
            operation.add_argument("--lease-id", required=name != "inspect")
        if name == "release":
            operation.add_argument("--proof", required=True)


def _command_group(commands, name, help_text, registrars) -> None:
    group = commands.add_parser(name, help=help_text)
    actions = group.add_subparsers(dest="command", required=True, metavar="COMMAND")
    for register in registrars:
        register(actions)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="ergora", description="Run and manage project workflows")
    result.add_argument("--version", action="version", version=__version__)
    result.add_argument("--home", type=Path, help="Set the persistent state directory")
    commands = result.add_subparsers(dest="group", required=True, metavar="COMMAND", title="commands")
    _register_project_parser(commands)
    _register_composition_parser(commands)
    _command_group(commands, "run", "Inspect and manage runs", (
        _register_graph_history_parser, _register_candidate_check_parser,
        _register_agent_parser, _register_review_parser,
        _register_handoff_parser, _register_evaluation_parser, _register_retrospective_parser,
    ))
    _register_tools_parser(commands)
    _command_group(commands, "ui", "Open the console and manage its appearance", (
        _register_web_parser, ui_cli.register_ui_parsers,
    ))
    _command_group(commands, "ops", "Manage services, state, and resources", (
        _register_state_parser, _register_services_parser, _register_gpu_pool_parser,
        cluster_cli.register_cluster_parser,
    ))
    ui_cli.register_doctor_parser(commands)
    return result


def _emit(output, code: int = 0) -> int:
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return code


def _read_utf8_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _handle_gpu_pool(args) -> int:
    from ergora.runtime import gpu_pool as local_gpu_pool
    from ergora.storage.assets import decode_record, read_regular_bytes

    def document(path):
        return decode_record(read_regular_bytes(Path(path), max_bytes=local_gpu_pool.FRAME_LIMIT))

    configuration = document(args.config)
    if args.operation == "inspect" and (args.session_id is not None or args.lease_id is not None):
        if args.session_id is None or args.lease_id is None:
            raise ValueError("Closed release inspection requires both --session-id and --lease-id")
        output = local_gpu_pool.observe_closed_release(configuration, args.session_id, args.lease_id)
    else:
        pool = local_gpu_pool.LocalGpuPool.connect(configuration)
        operations = {
            "inspect": pool.inspect,
            "request": lambda: pool.request(document(args.request)),
            "cancel": lambda: pool.cancel(args.request_id, document(args.origin)),
            "release": lambda: pool.release(args.lease_id, document(args.proof)),
            "reconcile": lambda: pool.reconcile(args.lease_id),
            "close": pool.close,
        }
        output = operations[args.operation]()
    code = 1 if output["status"] in ("unavailable", "rejected", "unknown") else 0
    return _emit(output, code)


def _handle_review_request(args) -> int:
    import ergora.agents.review_requests as review_requests

    operations = {
        "prepare-input": lambda: review_requests.prepare(
            args.source, source_kind=args.source_kind, source_sha256=args.source_sha256,
            manifest=args.manifest, manifest_digest=args.manifest_digest, instance=args.instance,
            destination=args.directory, max_prompt_bytes=args.max_prompt_bytes),
        "prepare-graph-task": lambda: review_requests.prepare_graph_task(
            args.source, source_sha256=args.source_sha256,
            manifest=args.manifest, manifest_digest=args.manifest_digest),
        "prepare-finding": lambda: review_requests.prepare_finding(
            State(args.home), args.project, args.source,
            source_kind=args.source_kind, source_sha256=args.source_sha256, manifest=args.manifest,
            manifest_digest=args.manifest_digest, finding=definition_bundles.read_json(args.finding),
            validator_manifest=args.validator_manifest, validator_manifest_digest=args.validator_manifest_digest,
            destination=args.directory, max_prompt_bytes=args.max_prompt_bytes, max_result_bytes=args.max_result_bytes),
        "verify-input": lambda: review_requests.verify(
            args.input, input_digest=args.input_digest, source=args.source,
            source_kind=args.source_kind, source_sha256=args.source_sha256, manifest_digest=args.manifest_digest),
    }
    if args.operation in operations:
        return _emit(operations[args.operation]())
    output = review_requests.report(
        State(args.home), args.project, args.source,
        source_kind=args.source_kind, source_sha256=args.source_sha256, manifest=args.manifest,
        manifest_digest=args.manifest_digest, runs=definition_bundles.read_json(args.runs),
        max_result_bytes=args.max_result_bytes, finding_validation=args.finding_validation)
    if args.format == "markdown":
        print(review_requests.markdown(output), end="")
        return 0
    return _emit(output)


def _handle_review(args) -> int:
    import ergora.development.review.packets as review_packets

    if args.operation == "hotspots":
        from ergora.development.review.hotspot_tool import render

        print(render(args.directory, sha256=args.sha256))
        return 0
    if args.operation in ("prepare-input", "prepare-graph-task", "prepare-finding", "verify-input", "report"):
        return _handle_review_request(args)
    if args.operation in ("collect", "read-source"):
        import ergora.development.review.sources as review_sources

        output = (review_sources.collect(
            definition_bundles.read_json(args.binding), args.number, args.repository,
            requirements=args.requirements, destination=args.directory, context_paths=args.context,
            evidence=args.evidence, max_source_bytes=args.max_source_bytes)
            if args.operation == "collect"
            else review_sources.read(args.directory, sha256=args.sha256))
        return _emit(output)
    if args.operation == "prepare":
        output = review_packets.prepare(
            args.repository, repository_id=args.repository_id, base=args.base,
            head=args.head, requirements=args.requirements, destination=args.directory,
            context_paths=args.context, evidence=args.evidence, comparison=args.comparison,
            max_source_bytes=args.max_source_bytes)
        return _emit(output)
    operation = review_packets.read if args.operation == "read" else review_packets.verify
    return _emit(operation(args.directory, sha256=args.sha256))


def _handle_handoff(args) -> int:
    import ergora.evidence.handoff as handoff

    output = (handoff.verify(args.path, sha256=args.sha256) if args.operation == "verify" else
              handoff.evidence(args.path, definition_bundles.read_json(args.selection) if args.selection else None,
                               sha256=args.sha256))
    return _emit({**output, "handoff_format": "job-zip"} if args.operation == "verify" else output)


def _handle_retrospective_document(args) -> int:
    import ergora.improvement.document_corrections as corrections

    if args.operation == "prepare-document":
        with args.correction.open("rb") as stream:
            raw = stream.read(min(max(args.max_material_bytes, 0), corrections.MAX_MATERIAL_BYTES) + 1)
        output = corrections.prepare(
            State(args.home), args.project, args.document, raw,
            source=args.source, revision=args.revision, manifest=args.manifest, instance=args.instance,
            destination=args.directory, max_prompt_bytes=args.max_prompt_bytes,
            max_material_bytes=args.max_material_bytes,
            parent_preview=corrections.read_preview(args.parent_preview) if args.parent_preview else None)
        return _emit(output)
    if args.operation == "check-document":
        return _emit(corrections.check(args.input, args.result, result_sha256=args.result_sha256,
                                       input_digest=args.input_digest))
    if args.operation == "preview-document":
        return _emit(corrections.preview(State(args.home), args.project, args.input, args.result,
                                         revision=args.revision, result_sha256=args.result_sha256,
                                         input_digest=args.input_digest))
    state, value = State(args.home), corrections.read_preview(args.preview)
    operations = {
        "apply-document": lambda: corrections.apply(
            state, args.project, value, revision=args.revision,
            candidate_digest=args.candidate_digest, base_sha256=args.base_sha256,
            scope_sha256=args.scope_sha256, confirm=args.confirm),
        "withdraw-document": lambda: corrections.withdraw(state, args.project, value, reason=args.reason),
        "document-status": lambda: corrections.status(state, args.project, value),
    }
    return _emit(operations[args.operation]())


def _handle_retrospective_prepare(args, retrospectives) -> int:
    with args.objective.open("rb") as stream:
        raw = stream.read(262145)
    if len(raw) > 262144:
        raise ValueError("Retrospective objective exceeds 256 KiB")
    options = {
        "packet_sha256": args.packet_sha256,
        "objective": raw.decode("utf-8-sig"),
        "manifest": args.manifest,
        "instance": args.instance,
        "destination": args.directory,
        "max_prompt_bytes": args.max_prompt_bytes,
    }
    state = State(args.home)
    selection = definition_bundles.read_json(args.selection)
    operations = {
        "prepare": lambda: retrospectives.prepare(
            state, args.project, args.packet, selection,
            name=args.skill, digest=args.digest, head_revision=args.head_revision, **options),
        "prepare-memory": lambda: retrospectives.prepare_memory(
            state, args.project, args.packet, selection,
            memory_id=args.memory_id, revision=args.revision, **options),
        "prepare-workflow": lambda: retrospectives.prepare_workflow(
            state, args.project, args.packet, selection,
            target_manifest=args.target_manifest, target_digest=args.target_digest,
            next_version=args.next_version, **options),
    }
    return _emit(operations[args.operation]())


def _observer_request(endpoint: str, data: dict) -> dict:
    """Send one bounded JSON request to the operator's metered inference service."""
    from http.client import HTTPException, HTTPSConnection
    from socket import SHUT_RDWR
    from threading import Timer
    from time import monotonic
    from urllib.parse import urlsplit

    url = urlsplit(endpoint)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError("Select an HTTPS data-only inference endpoint without embedded credentials")
    deadline = monotonic() + data["timeout_seconds"]
    payload = json.dumps(data, allow_nan=False).encode()
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise ValueError("Inference deadline expired before connection")
    connection = HTTPSConnection(url.hostname, url.port, timeout=remaining)
    timer = None
    try:
        connection.connect()
        sock = connection.sock
        assert sock is not None
        def expire():
            with suppress(OSError):
                sock.shutdown(SHUT_RDWR)
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise ValueError("Inference deadline expired before dispatch")
        timer = Timer(remaining, expire)
        timer.start()
        connection.request("POST", url.path or "/", payload,
                           {"Content-Type": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"Inference service returned HTTP {response.status}")
        raw = response.read(1_048_577)
        if len(raw) > 1_048_576:
            raise ValueError("Inference response exceeded capacity")
        return definition_bundles.parse_json(raw.decode(), "Metered inference response", finite=True, bounded=True)
    except HTTPException as error:
        raise ValueError("Unconfirmed inference service reply") from error
    finally:
        if timer is not None:
            timer.cancel()
            timer.join()
        connection.close()


def _replay_workflow_case(manifest, case, directory, budget, limits):
    from ergora.agents import replay

    return replay.run_case(manifest, case, directory, budget, limits,
                           send=lambda data: _observer_request(limits["endpoint"], data))


def _handle_retrospective_trial(args) -> int:
    if args.operation == "ablate":
        from ergora.improvement import evaluation

        try:
            report = evaluation.ablation_report(args.suite, args.archive, args.archive_sha256)
        except (KeyError, TypeError, ValueError, OSError) as error:
            return _emit({"complete": False, "eligible": False, "verdict": "inconclusive", "reason": str(error)}, 1)
        return _emit(report, 0 if report["complete"] else 1)

    from ergora.autopilot import observer_input
    from ergora.improvement import rsi_policy

    state = State(args.home, read_only=True)
    if args.operation == "observe":
        return _emit(rsi_policy.observe(state, args.project, args.run, args.snapshot, args.suite,
            wall_share=args.wall_share, cost_share=args.cost_share, read=observer_input.read,
            send=lambda data: _observer_request(args.endpoint, data)))
    return _emit(rsi_policy.verify(state, args.project, args.proposal, args.suite, args.expected_best,
                                   read=observer_input.read, replay=_replay_workflow_case))


def _handle_retrospective(args) -> int:
    import ergora.improvement.retrospectives as retrospectives

    if args.operation in {"observe", "verify", "ablate"}:
        return _handle_retrospective_trial(args)
    document_ops = (
        "prepare-document", "check-document", "preview-document",
        "apply-document", "withdraw-document", "document-status",
    )
    if args.operation in document_ops:
        return _handle_retrospective_document(args)
    check_ops = {
        "check": retrospectives.check,
        "check-memory": retrospectives.check_memory,
        "check-workflow": retrospectives.check_workflow,
    }
    if args.operation in check_ops:
        return _emit(check_ops[args.operation](args.input, args.result, result_sha256=args.result_sha256))
    export_ops = {
        "export": retrospectives.export,
        "export-memory": retrospectives.export_memory,
        "export-workflow": retrospectives.export_workflow,
    }
    if args.operation in export_ops:
        return _emit(export_ops[args.operation](
            args.input, args.result, args.destination,
            result_sha256=args.result_sha256, candidate_digest=args.candidate_digest))
    return _handle_retrospective_prepare(args, retrospectives)


def _handle_state(args) -> int:
    import ergora.operations.backups as backups

    root = resolve_home(args.home)
    operations = {
        "info": lambda: backups.info(root),
        "recovery-scope": lambda: backups.recovery_scope(root, args.project, task_id=args.task, expected=args.expected),
        "backup": lambda: backups.create(root, args.directory, offline=args.offline),
        "verify-backup": lambda: backups.verify(args.directory),
        "restore": lambda: backups.restore(root, args.directory, offline=args.offline),
    }
    return _emit(operations[args.operation]())


def _handle_serve(args) -> int:
    try:
        import uvicorn  # pyright: ignore[reportMissingImports]

        from ergora.interfaces.web import create_app, prepare_serve_token
    except ModuleNotFoundError as error:
        raise ValueError("Install ergora[web] to start the graphical console") from error
    token, token_path = prepare_serve_token(args.home)
    print(f"Ergora console at http://127.0.0.1:{args.port}/. Read the login token from {token_path}.",
          file=sys.stderr, flush=True)
    uvicorn.run(
        create_app(args.home, auth_token=token),
        host="127.0.0.1",
        port=args.port,
        proxy_headers=False,
        access_log=False,
    )
    return 0


def _project_import_reference(state: State, args):
    specification = _read_utf8_json(args.specification)
    if args.apply:
        if not args.preview_sha256:
            raise ValueError("Applying a legacy import requires --preview-sha256 from a reviewed preview")
        return registrations.apply_import(state, specification, args.revision, args.preview_sha256)
    if args.preview_sha256:
        raise ValueError("--preview-sha256 requires --apply")
    return registrations.preview_import(state, specification, args.revision)


def _project_role_bindings(state: State, args):
    matrix = model_routing.role_matrix(state, args.id, template=args.template)
    agent_backends.enrich_model_catalog(matrix["model_catalog"])
    return matrix


def _project_bind_roles(state: State, args):
    if args.dry_run and args.preview_sha256 is not None:
        raise ValueError("--preview-sha256 cannot be combined with --dry-run")
    explicit_bindings: dict[str, dict] = {}
    if args.bindings_file is not None:
        loaded = _read_utf8_json(args.bindings_file)
        if not isinstance(loaded, dict):
            raise ValueError("--bindings-file must contain a JSON object mapping agent roles to bindings")
        explicit_bindings.update(loaded)
    for spec in args.role_specs:
        role, binding = model_routing.parse_role_spec(spec)
        explicit_bindings[role] = binding
    tool_models = dict(model_routing.parse_tool_kv(item, label="tool-model") for item in args.tool_models) or None
    tool_efforts = dict(model_routing.parse_tool_kv(item, label="tool-effort") for item in args.tool_efforts) or None
    preview = model_routing.preview_role_bindings(
        state,
        args.id,
        model_routing.RoleSwitchRequest(
            expected_revision=args.revision,
            profile=args.profile,
            template=args.template,
            bindings=explicit_bindings or None,
            tool_models=tool_models,
            tool_efforts=tool_efforts,
        ),
    )
    if args.dry_run:
        return preview
    return model_routing.apply_role_bindings(
        state,
        args.id,
        expected_revision=args.revision,
        bindings=preview["resolved_bindings"],
        preview_sha256=args.preview_sha256,
    )


def _handle_project(args) -> int:
    state = State(args.home)
    operations = {
        "add": lambda: projects.create(state, args.id, args.repo),
        "list": lambda: projects.list_projects(state),
        "show": lambda: state.project(args.id),
        "config": lambda: projects.effective_configuration(state.project(args.id)),
        "correction-suggestions": lambda: projects.set_correction_suggestions(
            state, args.id, args.enabled == "true", args.revision),
        "register": lambda: registrations.register(state, _read_utf8_json(args.definition), args.revision),
        "registration": lambda: registrations.status(state, args.id),
        "resume-registration": lambda: registrations.resume(state, args.id, args.revision),
        "import-reference": lambda: _project_import_reference(state, args),
        "bind": lambda: projects.bind(state, args.id, args.layer, _read_utf8_json(args.binding), args.revision),
        "role-bindings": lambda: _project_role_bindings(state, args),
        "bind-roles": lambda: _project_bind_roles(state, args),
    }
    return _emit(operations[args.operation]())


def _handle_issue(args) -> int:
    state = State(args.home)
    operations = {
        "show": lambda: issues.show(state, args.project, args.issue_id),
        "capture": lambda: issues.capture(state, args.project, args.issue_id, args.revision),
        "snapshot": lambda: issues.snapshot(state, args.project, args.sha256),
        "snapshots": lambda: issues.snapshots(state, args.project, limit=args.limit, after=args.after),
        "link-task": lambda: issues.link_task(
            state, args.project, args.snapshot_sha256, args.task_id,
            args.creation_sha256, args.revision, args.reason),
        "links": lambda: issues.links(
            state, args.project, snapshot_sha256=args.snapshot_sha256,
            task_id=args.task_id, limit=args.limit, after=args.after),
        "writeback-prepare": lambda: issue_writebacks.prepare(
            state, args.project, args.task_id, args.revision,
            run_id=args.run_id, candidate_sha=args.candidate_sha),
        "writeback-label-prepare": lambda: issue_writebacks.prepare_label(
            state, args.project, args.task_id, args.revision,
            run_id=args.run_id, candidate_sha=args.candidate_sha, label_name=args.label_name),
        "candidate-observe": lambda: issues.remote_candidate(
            state, args.project, args.task_id, args.revision,
            run_id=args.run_id, candidate_sha=args.candidate_sha, base_branch=args.base_branch),
        "review-link": lambda: issues.link_review(
            state, args.project, args.task_id, args.revision,
            run_id=args.run_id, candidate_sha=args.candidate_sha, base_branch=args.base_branch,
            review_number=args.review_number, reason=args.reason),
        "review-link-show": lambda: issues.review_link(state, args.project, args.sha256),
        "writeback-status": lambda: issue_writebacks.status(state, args.project, args.intent_sha256),
        "writeback-send": lambda: issue_writebacks.send(
            state, args.project, args.intent_sha256, args.revision, confirm=args.confirm),
        "writeback-observe": lambda: issue_writebacks.observe(
            state, args.project, args.intent_sha256,
            comment_id=args.comment_id, page=args.page, cursor=args.cursor),
    }
    output = operations[args.operation]()
    code = (0 if output["status"] == "acknowledged" else 1) if args.operation == "writeback-send" else 0
    return _emit(output, code)


def _tools_routing_profiles():
    payload = model_routing.routing_profiles()
    agent_backends.enrich_model_catalog(payload["model_catalog"])
    return payload


def _handle_tools(args) -> int:
    operations = {
        "profiles": tools.installation_profiles,
        "routing-profiles": _tools_routing_profiles,
        "list": tools.catalog,
        "show": lambda: tools.describe(args.tool),
        "check": lambda: tools.doctor(State(args.home), args.project, probe=args.probe, timeout=args.timeout),
    }
    return _emit(operations[args.operation]())


def _handle_candidate_check(args) -> int:
    state = State(args.home)
    if args.operation == "worker":
        return _emit(check_operations.worker(state, args.project, args.request))
    operations = {
        "authorize": lambda: check_operations.authorize_candidate_check(
            state, args.project, args.operation_id, args.revision,
            args.request, args.request_sha256, confirm=args.confirm),
        "status": lambda: check_operations.candidate_check_status(
            state, args.project, args.operation_id, job_sha256=args.job_sha256),
        "stop": lambda: check_operations.stop_candidate_check(
            state, args.project, args.operation_id, args.job_sha256, confirm=args.confirm),
    }
    return _emit(operations[args.operation]())


def _handle_services(args) -> int:
    state = State(args.home)

    def _control():
        return services.control(
            state, args.project, args.operation, getattr(args, "names", []), args.revision,
            confirm=getattr(args, "confirm", False), timeout=args.timeout)

    operations = {
        "status": lambda: services.status(state, args.project),
        "logs": lambda: services.logs(state, args.project, args.name, offset=args.offset, limit=args.bytes, stderr=args.stderr),
        "start": _control,
        "stop": _control,
        "shutdown": _control,
    }
    output = operations[args.operation]()
    return _emit(output, 1 if output.get("outcome") in ("unconfirmed", "failed") else 0)


def _handle_composition_graph(args) -> int:
    from ergora.agents import graphs

    raw = b""
    if args.operation == "run":
        maximum = contracts.COMPOSITION_INPUT["properties"]["max_prompt_bytes"]["maximum"]
        with args.inputs.open("rb") as source:
            raw = source.read(maximum + 1)
        if len(raw) > maximum:
            raise ValueError("Workflow input file exceeds the supported input byte limit")
    stopped = False

    def request_stop(_signum, _frame):
        nonlocal stopped
        stopped = True

    handlers = {signum: signal.signal(signum, request_stop) for signum in (signal.SIGINT, signal.SIGTERM)}
    try:
        if args.operation == "run":
            output = graphs.run_graph(
                State(args.home), args.project, args.manifest, args.manifest_digest,
                definition_bundles.parse_json(raw.decode("utf-8-sig"), "Workflow inputs", finite=True),
                args.directory, args.max_prompt_bytes, args.timeout,
                stop_requested=lambda: stopped, mode=args.mode, codex_config=args.codex_config,
                recoverable=args.recoverable, pause_before_route=args.pause_before_route,
                packaging_consultation=args.packaging_consultation,
                backend_overrides=_read_utf8_json(args.backend_overrides) if args.backend_overrides is not None else None,
                use_project_bindings=args.use_project_bindings, routing_profile=args.routing_profile,
                allow_provider_switch=args.allow_provider_switch, backend_reason=args.backend_reason,
                allowed_tools=args.allow_tool)
        else:
            output = graphs.resume_graph(
                args.home, args.project, args.directory, args.manifest_digest,
                stop_requested=lambda: stopped, route_checkpoint=args.route_checkpoint,
                route_action=args.route_action, route_branch=args.route_branch)
    except KeyboardInterrupt:
        print("Workflow interrupted", file=sys.stderr)
        return 1
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)
    code = 0 if output["status"] in ("succeeded", "awaiting_route_decision") else 1
    return _emit(output, code)


def _read_cli_text_file(path: Path, option: str) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except OSError as error:
        reason = error.strerror or str(error)
        raise ValueError(
            f"{option} expects a readable UTF-8 file path (pass a file path, not inline text): {reason}"
        ) from error


def _read_cli_bounded_bytes_file(path: Path, option: str, limit: int) -> bytes:
    try:
        with path.open("rb") as source:
            return source.read(limit)
    except OSError as error:
        reason = error.strerror or str(error)
        raise ValueError(
            f"{option} expects a readable UTF-8 file path (pass a file path, not inline text): {reason}"
        ) from error


def _composition_prepare_input(args):
    task = _read_cli_bounded_bytes_file(
        args.task,
        "--task",
        contracts.COMPOSITION_INPUT["properties"]["max_prompt_bytes"]["maximum"] + 1,
    )
    evidence = _composition_evidence(args)
    if args.operation == "prepare":
        return workflow_definitions.prepare_input(
            resolve_home(args.home), args.id, args.version, args.instance,
            definition_bundles.read_json(args.grant), task, args.directory, args.max_prompt_bytes,
            original_evidence=evidence)
    return workflow_definitions.prepare_input_from_manifest(
        args.manifest, args.instance, task, args.directory, args.max_prompt_bytes, original_evidence=evidence)


def _composition_preview(args):
    from ergora.interfaces import composition_preview

    selection = definition_bundles.read_json(args.admission) if args.admission is not None else None
    return composition_preview.preview(
        resolve_home(args.home), args.id, args.version, definition_bundles.read_json(args.grant), selection)


def _composition_evidence(args) -> tuple[workflow_definitions.OriginalEvidenceRef, ...]:
    return tuple(workflow_definitions.OriginalEvidenceRef(*reference) for reference in args.original_evidence)


def _composition_check_input(args) -> dict:
    admission = agent_runs.check_input(
        State(args.home), args.project, args.directory,
        backend=args.backend, model=args.model, effort=args.effort, reason=args.backend_reason, mode=args.mode,
        codex_config=args.codex_config, input_digest=args.input_digest,
        use_project_bindings=args.use_project_bindings, routing_profile=args.routing_profile,
        allow_provider_switch=args.allow_provider_switch, readonly_evidence=_composition_evidence(args))
    return agent_backends.attach_inference_routing(admission, mode=args.mode, codex_config=args.codex_config)


def _composition_lock(args) -> dict:
    if args.preset is not None:
        if any(value is not None for value in (args.id, args.version, args.grant)):
            raise ValueError("Select --preset or a Workflow ID, version and --grant")
        return workflow_packages.write_preset_lock(args.preset, args.output)
    if not args.id or not args.version or args.grant is None:
        raise ValueError("Supply a Workflow ID, version and --grant, or select --preset")
    return workflow_packages.write_lock(
        resolve_home(args.home), args.id, args.version, definition_bundles.read_json(args.grant), args.output,
    )


def _composition_inspect_graph(args):
    from ergora.agents.graphs import inspect_graph

    return inspect_graph(State(args.home, read_only=True), args.project, args.directory, args.manifest_digest)


def _handle_graph_history(args) -> int:
    if args.operation in {"receipts", "recheck-notice"}:
        from ergora.agents.check_operations import candidate_check_status
        from ergora.graph import history
        from ergora.graph.receipts import CampaignFiles

        state = State(args.home, read_only=True)
        if args.operation == "receipts":
            return _emit(history.inspect(state.root, args.project, args.selection, online=args.online))
        return _emit(history.recheck_notice(state, CampaignFiles(state.root, args.project, args.selection),
                                            args.payload, args.signature, candidate_check_status))
    if args.operation == "recover":
        return _handle_composition_graph(args)
    if args.operation == "inspect":
        return _emit(_composition_inspect_graph(args))
    return _emit(agent_runs.inspect_run(State(args.home, read_only=True), args.project, args.id,
                                        max_result_bytes=args.max_result_bytes))


def _handle_composition(args) -> int:
    if args.operation == "revise" and args.impact:
        options = _definition_revision_options(args)
        if options.pop("publish"):
            raise ValueError("--impact requires --check or --preview-resources")
        output = workflow_definitions.revision_impact(
            resolve_home(args.home), args.id, args.version,
            args.base_digest, selection=definition_bundles.read_json(args.impact), **options)
        return _emit(output, 0 if output["impact"]["status"] == "checked" else 1)
    if args.operation == "run":
        return _handle_composition_graph(args)
    operations = {
        "presets": workflow_definitions.presets,
        "install-preset": lambda: workflow_definitions.install_preset(State(args.home), args.id),
        "lock": lambda: _composition_lock(args),
        "sync": lambda: workflow_packages.sync(
            resolve_home(args.home), args.lockfile, source=args.source, check=args.check,
        ),
        "check": lambda: workflow_definitions.inspect_bundle(args.directory, material=args.material),
        "plan-revisions": lambda: workflow_definitions.plan_revisions(
            resolve_home(args.home), definition_bundles.read_json(args.selection)),
        "preview": lambda: _composition_preview(args),
        "prepare-manifest": lambda: workflow_definitions.prepare_manifest(
            resolve_home(args.home), args.id, args.version, definition_bundles.read_json(args.grant), args.directory),
        "freeze-manifest": lambda: workflow_definitions.freeze_manifest(
            resolve_home(args.home), args.id, args.version, definition_bundles.read_json(args.grant), args.preview_sha256),
        "show-manifest": lambda: workflow_definitions.frozen_manifest(
            resolve_home(args.home), args.preview_sha256, material=args.material),
        "prepare": lambda: _composition_prepare_input(args),
        "prepare-from-manifest": lambda: _composition_prepare_input(args),
        "verify-input": lambda: workflow_definitions.inspect_input(args.directory, material=args.material),
        "verify-manifest": lambda: workflow_definitions.inspect_manifest(args.directory, material=args.material),
        "check-input": lambda: _composition_check_input(args),
        "run-input": lambda: agent_runs.run_input(
            State(args.home), args.project, args.directory, args.timeout,
            inactivity_timeout=args.inactivity_timeout,
            backend=args.backend, model=args.model, effort=args.effort, reason=args.backend_reason,
            codex_config=args.codex_config, mode=args.mode, input_digest=args.input_digest,
            use_project_bindings=args.use_project_bindings, routing_profile=args.routing_profile,
            allow_provider_switch=args.allow_provider_switch, readonly_evidence=_composition_evidence(args)),
        "import": lambda: workflow_definitions.import_bundle(State(args.home), args.directory),
        "revise": lambda: workflow_definitions.revise(
            State(args.home), args.id, args.version, args.base_digest, **_definition_revision_options(args)),
        "file": lambda: workflow_definitions.read_file(
            State(args.home), args.id, args.version, args.base_digest, args.path, offset=args.offset, limit=args.limit),
        "list": lambda: workflow_definitions.definitions(State(args.home)),
        "show": lambda: workflow_definitions.get(State(args.home), args.id, args.version, material=args.material),
        "export": lambda: workflow_definitions.export(State(args.home), args.id, args.version, args.directory),
    }
    output = operations[args.operation]()
    failed = ((args.operation == "run-input" and output["status"] != "succeeded")
              or (args.operation == "preview" and output.get("route_admission", {}).get("capability", {}).get("status") == "blocked")
              or (args.operation == "sync" and output["status"] == "missing"))
    return _emit(output, int(failed))


def _handle_agent_definition(args):
    if args.definition_operation == "check":
        return agent_definitions.inspect_bundle(args.directory, material=args.material)
    state = State(args.home)
    operations = {
        "import": lambda: agent_definitions.import_bundle(state, args.directory),
        "revise": lambda: agent_definitions.revise(state, args.id, args.version, args.base_digest,
                                                   **_definition_revision_options(args)),
        "file": lambda: agent_definitions.read_file(state, args.id, args.version, args.base_digest, args.path,
                                                    offset=args.offset, limit=args.limit),
        "list": lambda: agent_definitions.definitions(state, role=args.role, specialty=args.specialty),
        "show": lambda: agent_definitions.get(state, args.id, args.version, material=args.material),
        "export": lambda: agent_definitions.export(state, args.id, args.version, args.directory),
    }
    return operations[args.definition_operation]()


def _agent_continue_operation(state: State, args):
    prompt = _read_cli_text_file(args.prompt, "--prompt")
    if args.wait_for_slot:
        return agent_runs.continue_session(
            state, args.project, args.id, args.parent, prompt,
            expected_revision=args.revision, intent_id=args.intent, timeout=args.timeout, wait_for_slot=True)
    return agent_runs.continue_session(
        state, args.project, args.id, args.parent, prompt,
        expected_revision=args.revision, intent_id=args.intent, timeout=args.timeout)


def _handle_agent(args) -> int:
    state = State(args.home)
    operations = {
        "sessions": lambda: agent_runs.sessions(state, args.project, after=args.after, limit=args.limit, intent_id=args.intent),
        "session": lambda: agent_runs.inspect_session(state, args.project, args.id, after=args.after, limit=args.limit),
        "continuation-receipt": lambda: agent_runs.continuation_receipt(state, args.project, args.id, args.parent, args.intent),
        "continue": lambda: _agent_continue_operation(state, args),
        "stop": lambda: agent_runs.stop_session(state, args.project, args.id, args.run, intent_id=args.intent),
        "runs": lambda: agent_runs.runs(state, args.project),
        "output": lambda: agent_runs.output(
            state, args.project, args.id, native_history=args.native_history,
            offset=args.history_offset, limit=args.history_limit, revision=args.history_revision),
        "run": lambda: agent_runs.run_agent(
            state, args.project, args.role, _read_cli_text_file(args.prompt, "--prompt"),
            args.timeout, args.skill, args.recall, args.template,
            session_intent=args.session_intent, expected_revision=args.revision, codex_config=args.codex_config,
            **({"active_fixed_check": args.active_fixed_check} if args.active_fixed_check is not None else {})),
    }
    output = operations[args.operation]()
    code = 0 if args.operation not in ("run", "continue") or output["status"] == "succeeded" else 1
    return _emit(output, code)


def _handle_native_tool(args) -> int:
    if args.tool != "forgekernel":
        raise ValueError(f"Native run management is unavailable for {args.tool!r}")
    state = State(args.home)
    if args.operation == "list":
        output = kernel.listing(state, args.project)
    elif args.operation in ("plan", "prepare"):
        output = kernel.create(state, args.project, args.operation, args.timeout)
    else:
        output = kernel.operate(state, args.project, args.id, args.operation, args.timeout,
                                getattr(args, "reconcile_reason", None))
    failed = isinstance(output, dict) and output["status"] in (
        "failed", "outcome_unknown", "timed_out", "cancelled", "native_failed",
    )
    return _emit(output, 1 if failed else 0)


def _handle_memory_shared(args) -> int:
    from ergora.improvement import shared_cases

    if args.shared_operation == "publish":
        return _emit(shared_cases.publish(args.library, args.draft, args.expected_revision, sha256=args.sha256))
    facts = {name: getattr(args, name) for name in ("project", "technology", "environment", "version")
             if getattr(args, name) is not None}
    if args.shared_operation == "search":
        limit = shared_cases.DEFAULT_LIMIT if args.limit is None else args.limit
        return _emit(shared_cases.search(args.library, args.query, limit=limit, facts=facts))
    return _emit(shared_cases.show(args.library, args.id, revision=args.revision, sha256=args.sha256, facts=facts))


def _handle_memory(args) -> int:
    if args.operation == "shared":
        return _handle_memory_shared(args)
    state = State(args.home)
    operations = {
        "list": lambda: memory.records(state, args.project),
        "catalog": lambda: memory.catalog(state, args.project),
        "search": lambda: memory.search(state, args.project, args.query, args.limit),
        "sync": lambda: memory.sync(state, args.project, args.rebuild),
        "history": lambda: memory.history(state, args.project, args.id),
        "delete": lambda: memory.delete(state, args.project, args.id, args.revision),
        "restore": lambda: memory.restore(state, args.project, args.id, args.from_revision, args.revision),
        "save": lambda: memory.save(
            state, args.project, args.text.read_bytes().decode("utf-8"),
            {"uri": args.source, "revision": args.source_revision}, args.id, args.revision,
            **({"expires_at": args.expires_at} if hasattr(args, "expires_at") else {})),
    }
    return _emit(operations[args.operation]())


def _handle_skill(args) -> int:
    state = State(args.home)
    operations = {
        "import": lambda: skill_assets.import_bundle(state, args.project, args.directory, args.hypothesis),
        "list": lambda: {**skill_assets.versions(state, args.project), "available_shared_skills": workflow_definitions.bundled_skill_ids()},
        "export": lambda: skill_assets.export(state, args.project, args.digest, args.destination),
        "adopt": lambda: skills.adopt(state, args.project, args.baseline_run, args.candidate_run, args.revision, args.reason),
        "rollback": lambda: skill_assets.rollback(state, args.project, args.name, args.digest, args.revision, args.reason),
    }
    return _emit(operations[args.operation]())


def _handle_evaluation(args) -> int:
    state = State(args.home)
    operations = {
        "register": lambda: evaluation.register(state, args.project, _read_utf8_json(args.manifest)),
        "list": lambda: evaluation.listing(state, args.project),
        "show": lambda: evaluation.get(state, args.project, args.id),
        "compare": lambda: evaluation.compare(state, args.project, args.baseline_run, args.candidate_run),
    }
    if args.operation in operations:
        return _emit(operations[args.operation]())
    output = evaluation.evaluate(state, args.project, args.digest, args.suite)
    return _emit(output, 0 if output["status"] == "succeeded" else 1)


def _handle_research(args) -> int:
    state = State(args.home)
    if args.operation == "run":
        output = research.run(state, args.project, args.urls, args.max_bytes, args.timeout, args.allow_private, args.id)
        return _emit(output, 0 if output["status"] == "succeeded" else 1)
    operations = {
        "list": lambda: research.listing(state, args.project),
        "show": lambda: research.get(state, args.project, args.id),
        "cancel": lambda: research.cancel(state, args.project, args.id),
        "proposal": lambda: research.proposal(state, args.project, args.id),
        "review": lambda: research.review(state, args.project, args.id, args.status, args.revision, args.reason),
    }
    return _emit(operations[args.operation]())


_COMMAND_HANDLERS = {
    "autopilot": autopilot_cli.handle_autopilot,
    "cluster": cluster_cli.handle_cluster,
    "remote-github": cluster_cli.handle_remote_github,
    "gpu-pool": _handle_gpu_pool,
    "review": _handle_review,
    "handoff": _handle_handoff,
    "retrospective": _handle_retrospective,
    "state": _handle_state,
    "web": _handle_serve,
    "project": _handle_project,
    "issue": _handle_issue,
    "tools": _handle_tools,
    "candidate-check": _handle_candidate_check,
    "services": _handle_services,
    "workflow": _handle_composition,
    "graph": _handle_graph_history,
    "agent": _handle_agent,
    "agent-definitions": lambda args: _emit(_handle_agent_definition(args)),
    "native-tool": _handle_native_tool,
    "memory": _handle_memory,
    "skill": _handle_skill,
    "evaluation": _handle_evaluation,
    "research": _handle_research,
    "terminal": ui_cli.handle_tui,
    "theme": ui_cli.handle_theme,
    "pet": ui_cli.handle_pet,
    "doctor": ui_cli.handle_doctor,
    "status": ui_cli.handle_status,
    "resume": ui_cli.handle_resume,
    "keymap": ui_cli.handle_keymap,
}


class _BrokenStdoutPipeError(Exception):
    """Sentinel raised when writing or flushing CLI stdout loses its pipe reader."""


class _GuardedStdout:
    """Translate a closed stdout pipe into the CLI's normal early exit."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def _is_broken_pipe(self, error: OSError) -> bool:
        if isinstance(error, BrokenPipeError):
            return True
        # Windows CRT writes can report EINVAL when the reader closes the pipe.
        if os.name == "nt" and error.errno == errno.EINVAL:
            with suppress(AttributeError, OSError, ValueError):
                return stat.S_ISFIFO(os.fstat(self._stream.fileno()).st_mode)
        return False

    def write(self, data: str) -> int:
        try:
            return self._stream.write(data)
        except OSError as error:
            if self._is_broken_pipe(error):
                raise _BrokenStdoutPipeError() from error
            raise

    def writelines(self, lines: Any) -> None:
        try:
            self._stream.writelines(lines)
        except OSError as error:
            if self._is_broken_pipe(error):
                raise _BrokenStdoutPipeError() from error
            raise

    def flush(self) -> None:
        try:
            self._stream.flush()
        except OSError as error:
            if self._is_broken_pipe(error):
                raise _BrokenStdoutPipeError() from error
            raise

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def _silence_broken_stream(stream: Any, process_stream: Any) -> None:
    """Redirect a broken process stdio FD to os.devnull so shutdown flush stays quiet."""
    if stream is None or stream is not process_stream:
        return
    try:
        fd = stream.fileno()
        devnull = os.open(os.devnull, os.O_WRONLY)
    except (AttributeError, OSError, ValueError):
        return
    try:
        with suppress(OSError):
            os.dup2(devnull, fd)
        with suppress(OSError):
            stream.flush()
    finally:
        os.close(devnull)


def _flush_stdout() -> None:
    if sys.stdout is not None:
        sys.stdout.flush()


def _flush_stderr_safely() -> None:
    if sys.stderr is None:
        return
    try:
        sys.stderr.flush()
    except BrokenPipeError:
        _silence_broken_stream(sys.stderr, sys.__stderr__)


def _write_stderr_error(message: str) -> None:
    if sys.stderr is None:
        return
    try:
        print(message, file=sys.stderr)
        sys.stderr.flush()
    except BrokenPipeError:
        _silence_broken_stream(sys.stderr, sys.__stderr__)


def _resolve_argv(command_parser: argparse.ArgumentParser, argv: list[str]) -> tuple[str, ...]:
    try:
        return resolve_command_argv(command_parser, argv).argv
    except CommandCompletionError as error:
        try:
            command_parser.error(str(error))
        except BrokenPipeError:
            _silence_broken_stream(sys.stderr, sys.__stderr__)
            raise SystemExit(2) from None
        except SystemExit:
            _flush_stderr_safely()
            raise


def _flush_exit_streams(original_stdout: Any) -> None:
    try:
        _flush_stdout()
    except _BrokenStdoutPipeError:
        _silence_broken_stream(original_stdout, sys.__stdout__)
    _flush_stderr_safely()


def _dispatch_parsed(command_parser: argparse.ArgumentParser, resolved_argv: tuple[str, ...]) -> int:
    original_stdout = sys.stdout
    if original_stdout is not None:
        sys.stdout = cast(Any, _GuardedStdout(original_stdout))
    try:
        args = command_parser.parse_args(resolved_argv)
        code = _COMMAND_HANDLERS[args.command](args)
        _flush_stdout()
        return code
    except _BrokenStdoutPipeError:
        _silence_broken_stream(original_stdout, sys.__stdout__)
        return 0
    except SystemExit:
        _flush_exit_streams(original_stdout)
        raise
    except (ValueError, OSError, RuntimeError) as error:
        _write_stderr_error(f"ERROR: {error}")
        return 2
    finally:
        sys.stdout = original_stdout


def main(argv: list[str] | None = None) -> int:
    if os.name == "nt":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8")
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv and sys.stdin.isatty() and sys.stdout.isatty():
        return ui_cli.launch_default_tui()
    command_parser = parser()
    resolved_argv = _resolve_argv(command_parser, argv)
    return _dispatch_parsed(command_parser, resolved_argv)
