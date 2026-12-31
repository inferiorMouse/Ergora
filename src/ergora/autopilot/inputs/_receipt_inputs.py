"""Authenticate original Agent inputs, dispatch budgets and delivery evidence."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict, Unpack

from ergora.agents import run_inspection
from ergora.autopilot.inputs import _grants, _views
from ergora.autopilot.policy import profiles
from ergora.autopilot.state import _evidence, _projections
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.definitions import evidence_report
from ergora.definitions import workflows as workflow_definitions
from ergora.definitions.agents import MAX_RESULT_BYTES, response_text
from ergora.evidence import agent_sources
from ergora.storage.assets import parse_json, read_regular_bytes
from ergora.storage.state import State

_AGENT_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_SHA256 = re.compile(r"[a-f0-9]{64}")
_MCP_MODES = frozenset({"task-mcp", "workspace-task-mcp"})


class ReceiptVerificationError(ValueError):
    """A completed leaf lacks its matching original receipt."""

    def __init__(self, leaf_path: str, reason: str) -> None:
        self.leaf_path = leaf_path
        self.reason = reason
        super().__init__(f"Leaf {leaf_path} {reason}")


def effective_leaf_mode(config: dict[str, Any], leaf_path: str, *, run: dict[str, Any] | None = None) -> str:
    """Return the explicit mode for this instance, inheriting the run mode when omitted."""
    if _projections.is_blind_proposer_leaf(config, leaf_path, run=run):
        return "text-only"
    override = config.get("routing", {}).get("node_overrides", {}).get(leaf_path)
    if isinstance(override, dict) and isinstance(override.get("mode"), str):
        return override["mode"]
    return str(config["mode"])


def requires_mcp_receipt(run: dict, leaf: dict, *, native: bool = True) -> bool:
    if "capability" in leaf or effective_leaf_mode(run["config"], leaf["path"], run=run) not in _MCP_MODES:
        return False
    context, admission = run["initial_context"], run.get("admission") or {}
    node = (run.get("node_states") or {}).get(leaf["path"], {})
    return ("owner_clock" in run or bool(_grants.spilled_context(context, leaf))
            or leaf["path"] in admission.get("mandatory_skill_attachments", ())
            # A retryable response needs the original scoped audit even without attachments.
            or (native and (leaf.get("readonly_safe") or leaf.get("permissions", {}).get("network") == ["web_search"]
                            or evidence_report.is_evidence_report_leaf(leaf)
                            or bool(node.get("experiment_catalog") or node.get("resume_handle"))
                            or any("handle" in item for item in _grants.sibling_pointers(run, node))
                            or leaf["path"] == admission.get("stop_on", {}).get("producer")
                            or leaf["path"] in admission.get("optional_skill_references", ())))
            or context.get("review_packet", {}).get("inventory_sha256") is not None
            or bool(_grants.spilled_evidence(context)) or bool(scoped_evidence(run, leaf["path"]))
            or _views.leaf_receives_initial_repo_view(run, leaf) or requires_candidate_repo_view(run, leaf))


_MAX_WORKFLOW_DEFAULT_LEAF_TIMEOUT = profiles.PERSISTENT_TRIAL_WRITER_TIMEOUT_SECONDS


def _leaf_extended_default_timeout(
    run: dict[str, Any], leaf: dict[str, Any], *, dispatch_budget: dict[str, Any] | None = None,
) -> int | None:
    budget = _effective_budget_for_leaf(run, leaf, dispatch_budget=dispatch_budget)
    effective_wall = budget.get("wall_seconds")
    if type(effective_wall) is not int or effective_wall <= 3600:
        return None
    path = leaf.get("path")
    if not isinstance(path, str) or not path:
        return None
    if "leaf_timeout_seconds" in profiles.explicit_leaf_timeouts(run["config"], path):
        return None
    admission = run.get("admission")
    resolved = admission.get("resolved_timeouts") if isinstance(admission, dict) else None
    policy = resolved.get(path) if isinstance(resolved, dict) else None
    entry = policy.get("leaf_timeout_seconds") if isinstance(policy, dict) else None
    if not isinstance(entry, dict):
        return None
    value, source = entry.get("value"), entry.get("source")
    cap = min(effective_wall, _MAX_WORKFLOW_DEFAULT_LEAF_TIMEOUT, profiles.workflow_default_ceiling(run["admission"], path))
    valid_sources = {
        f"workflow_defaults[{ancestor!r}].leaf_timeout_seconds"
        for ancestor in profiles.leaf_lineage(path)
    }
    if type(value) is int and 3600 < value <= cap and isinstance(source, str) and source in valid_sources:
        return value
    return None


def _effective_budget_for_leaf(
    run: dict[str, Any], leaf: dict[str, Any] | None = None, *, dispatch_budget: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if dispatch_budget is not None:
        return dispatch_budget
    if leaf is not None:
        node = (run.get("node_states") or {}).get(leaf["path"])
        if isinstance(node, dict) and (node.get("status") == "completed" or "dispatch_budget" in node):
            budget = node.get("dispatch_budget")
            if not isinstance(budget, dict) or any(type(budget.get(k)) is not int or budget[k] < 1 for k in ("wall_seconds", "max_rounds")):
                raise ReceiptVerificationError(leaf["path"], "missing or invalid original dispatch budget")
            return budget
    return run["config"]["budget"]


def extended_wall_grant(
    run: dict[str, Any], leaf: dict[str, Any] | None = None, *, dispatch_budget: dict[str, Any] | None = None,
) -> int | None:
    budget = _effective_budget_for_leaf(run, leaf, dispatch_budget=dispatch_budget)
    wall = profiles.declared_budget(budget).get("wall_seconds")
    if wall is not None and wall > 3600:
        return wall
    if leaf is not None:
        return _leaf_extended_default_timeout(run, leaf, dispatch_budget=budget)
    grants = [
        grant
        for item in run.get("leaves", ())
        if isinstance(item, dict) and (grant := _leaf_extended_default_timeout(run, item, dispatch_budget=dispatch_budget)) is not None
    ]
    return max(grants) if grants else None


def requires_leaf_envelope(
    run: dict[str, Any], leaf: dict[str, Any], *, dispatch_budget: dict[str, Any] | None = None,
) -> bool:
    return (
        "owner_clock" in run
        # A writer may suspend even on its first, otherwise attachment-free attempt.
        or ws_identity.workspace_authorized(run["config"], leaf)
        or _projections.is_fact_rich_narrative_blind_leaf(run["config"], leaf["path"], run=run)
        or evidence_report.is_evidence_report_leaf(leaf)
        or requires_mcp_receipt(run, leaf)
        or extended_wall_grant(run, leaf, dispatch_budget=dispatch_budget) is not None
    )


def mcp_identity(parent: str, path: str, number: int, grant: str | None) -> dict | None:
    if grant is None:
        return None
    return {"parent_run_id": parent, "instance": path, "dispatch_round": number, "grant_sha256": grant}


@dataclass(frozen=True)
class PacketDiff:
    name: str
    sha256: str
    content: bytes
    entries: tuple[dict[str, Any], ...]

    def plan(self, route: str) -> dict:
        return {"route": route, "name": self.name, "sha256": self.sha256, "size": len(self.content),
                "entries": [entry["name"] for entry in self.entries]}

    def visible(self, run: dict, leaf: dict) -> bool:
        projection = _projections.effective_run_projection(run, leaf)
        return not projection.strip_operator_evidence and all(
            _projections.attachment_entry_visible_for_leaf(run, leaf, item, projection=projection)
            for item in ({"name": self.name}, *self.entries)
        )


def packet_diff_entries(run: dict[str, Any]) -> PacketDiff | None:
    """Locate the complete frozen review-packet diff entries in initial_context['evidence_files'], if not spilled."""
    ctx = run.get("initial_context") or {}
    meta = ctx.get("review_packet")
    if not isinstance(meta, dict):
        return None
    diff_name = meta.get("diff_name")
    diff_sha = meta.get("diff_sha256")
    diff_bytes = meta.get("diff_bytes")
    packet_sha = meta.get("packet_sha256")
    if (
        not isinstance(diff_name, str) or not diff_name
        or not isinstance(diff_sha, str) or not diff_sha
        or type(diff_bytes) is not int or diff_bytes <= 0
        or not isinstance(packet_sha, str) or len(packet_sha) < 12
    ):
        return None
    prefix = f"review-packet-{packet_sha[:12]}"
    raw_items = [item for item in ctx.get("evidence_files", ()) if isinstance(item, dict)]
    matched = [item for item in raw_items if item.get("name") == diff_name]
    if not matched:
        part_prefix = f"{prefix}-diff-part"
        matched = [
            item for item in raw_items
            if isinstance(item.get("name"), str)
            and item["name"].startswith(part_prefix)
            and item["name"].endswith(".patch")
        ]
    if not matched:
        return None
    joined = "".join(str(item.get("text", "")) for item in matched).encode("utf-8")
    if len(joined) != diff_bytes or hashlib.sha256(joined).hexdigest() != diff_sha:
        return None
    return PacketDiff(diff_name, diff_sha, joined, tuple(matched))


def inlined_packet_diff(run: dict[str, Any], leaf_path: str) -> tuple[workflow_definitions.OperatorEvidence, ...]:
    """Return the authenticated complete review-packet diff to inline for leaf_path per frozen admission plan."""
    delivery = ((run.get("admission") or {}).get("packet_diff_delivery") or {}).get(leaf_path)
    if not isinstance(delivery, dict) or delivery.get("route") != "inline":
        return ()
    if effective_leaf_mode(run["config"], leaf_path, run=run) not in _MCP_MODES:
        raise ReceiptVerificationError(leaf_path, "inlined packet diff requires scoped task-mcp delivery")
    found = packet_diff_entries(run)
    if found is None:
        raise ReceiptVerificationError(leaf_path, "inlined packet diff is missing from frozen operator evidence")
    if delivery != found.plan("inline"):
        raise ReceiptVerificationError(leaf_path, "frozen packet diff delivery plan differs from packet evidence")
    leaf = next((item for item in run.get("leaves", ()) if item["path"] == leaf_path), None)
    if leaf is None or not found.visible(run, leaf):
        raise ReceiptVerificationError(leaf_path, "inlined packet diff violates leaf attachment exclusions")
    return (workflow_definitions.OperatorEvidence(found.name, found.content),)


def scoped_evidence(run: dict[str, Any], leaf_path: str) -> tuple[workflow_definitions.OperatorEvidence, ...]:
    if effective_leaf_mode(run["config"], leaf_path, run=run) not in _MCP_MODES:
        return ()
    inlined = inlined_packet_diff(run, leaf_path)
    inlined_names: set[str] = set()
    if inlined:
        delivery = ((run.get("admission") or {}).get("packet_diff_delivery") or {}).get(leaf_path) or {}
        inlined_names = set(delivery.get("entries") or ())
    leaf = next((item for item in run.get("leaves", ()) if isinstance(item, dict) and item.get("path") == leaf_path), None)
    raw_items = [
        item for item in run["initial_context"].get("evidence_files", [])
        if not (isinstance(item, dict) and item.get("name") in inlined_names)
    ]
    if leaf is not None:
        projection = _projections.effective_run_projection(run, leaf)
        raw_items = [
            item for item in raw_items
            if _projections.attachment_entry_visible_for_leaf(run, leaf, item, projection=projection)
        ]
    return _evidence.task_mcp_parts(raw_items)


def verify_operator_evidence(run: dict[str, Any], request: dict[str, Any], leaf_path: str | None = None) -> None:
    target = leaf_path if leaf_path is not None else str(request.get("instance") or "")
    expected = workflow_definitions.operator_evidence_index(scoped_evidence(run, target))
    if request.get("operator_evidence", []) != expected:
        raise ReceiptVerificationError(target, "sealed operator evidence differs from the original Autopilot run")
    expected_inlined = [
        (item.name, hashlib.sha256(item.content).hexdigest(), len(item.content))
        for item in inlined_packet_diff(run, target)
    ]
    actual_inlined = [
        (entry.get("name"), entry.get("sha256"), entry.get("size"))
        for entry in request.get("inlined_evidence", ())
        if isinstance(entry, dict)
    ]
    if actual_inlined != expected_inlined:
        raise ReceiptVerificationError(target, "sealed inlined patch proof differs from the frozen delivery plan")


def task_header(
    run: dict[str, Any],
    leaf: dict[str, Any],
    dispatch_round: int,
    *,
    max_rounds: int | None = None,
    legacy: bool = False,
) -> list[str]:
    effective_max = max_rounds if max_rounds is not None else int(_effective_budget_for_leaf(run, leaf)["max_rounds"])
    run_line = f"Autopilot Run: {run['run_id']} (round {dispatch_round}/{effective_max})"
    policy_line = f"Projection Policy: {run['projection_policy']}"
    lines = [f"Target Leaf: {leaf['path']} (role={leaf['role']})"]
    if len(run["leaves"]) > 1:
        lines.append(workflow_definitions.LEAF_SCOPE_NOTE.removesuffix("\n"))
    lines.extend([run_line, policy_line] if legacy else [policy_line, run_line])
    return lines


def report_envelope(run: dict, leaf: dict) -> dict:
    if not evidence_report.is_evidence_report_leaf(leaf):
        return {}
    path = leaf["path"]
    inline = not (scoped_evidence(run, path) or inlined_packet_diff(run, path))
    return {"public_audience": evidence_report.public_audience_from_initial_context(run["initial_context"]),
            "report_sources": _projections.report_inline_sources(run, leaf, inline_evidence=inline)}


def _verify_task_envelope(envelope: object, run: dict, leaf: dict, dispatch_round: int, eff_budget: dict) -> None:
    path = leaf["path"]
    if report := report_envelope(run, leaf):
        if not isinstance(envelope, dict) or envelope.get("public_audience") is not report["public_audience"]:
            raise ReceiptVerificationError(path, "report audience differs from frozen operator inputs")
        if envelope.get("report_sources") != report["report_sources"]:
            raise ReceiptVerificationError(path, "report sources differ from the delivered projection")
    elif isinstance(envelope, dict) and ("public_audience" in envelope or "report_sources" in envelope):
        raise ReceiptVerificationError(path, "unexpected report audience on a non-report leaf")
    spilled_upstream = envelope.get("spilled_upstream") if isinstance(envelope, dict) else None
    workspace_artifacts = envelope.get("workspace_artifacts") if isinstance(envelope, dict) else None
    mode = effective_leaf_mode(run["config"], path, run=run)
    if (spilled_upstream or workspace_artifacts) and mode not in _MCP_MODES:
        raise ReceiptVerificationError(path, "spilled upstream or workspace artifacts require task-mcp mode")
    projection = _projections.effective_run_projection(run, leaf)
    is_blind = projection.mode == _projections.PROJECTION_BLIND_PROBLEM_BRIEF
    is_fact_rich = projection.mode == _projections.PROJECTION_FACT_RICH_NARRATIVE_BLIND
    expects_envelope = requires_leaf_envelope(run, leaf, dispatch_budget=eff_budget) or (
        mode in _MCP_MODES and bool(spilled_upstream or workspace_artifacts)
    )
    if expects_envelope or (is_blind and envelope is not None):
        if not isinstance(envelope, dict) or type(envelope.get("dispatch_round")) is not int or (
            envelope.get("parent_run_id"), envelope.get("instance"), envelope.get("dispatch_round"),
        ) != (run["run_id"], path, dispatch_round):
            raise ReceiptVerificationError(path, "frozen input differs from its original owner, instance or dispatch round")
    elif envelope is not None:
        raise ReceiptVerificationError(path, "owner-bound input requires its original owner receipts")
    if is_fact_rich:
        if (
            not isinstance(envelope, dict)
            or envelope.get("leaf_projection") != _projections.PROJECTION_FACT_RICH_NARRATIVE_BLIND
            or not isinstance(envelope.get("required_repo_view_sha256"), str)
            or _SHA256.fullmatch(envelope["required_repo_view_sha256"]) is None
        ):
            raise ReceiptVerificationError(path, "fact_rich_narrative_blind input lacks its frozen projection envelope")
    elif is_blind:
        if isinstance(envelope, dict) and (
            envelope.get("leaf_projection") not in (None, _projections.PROJECTION_BLIND_PROBLEM_BRIEF)
            or "required_repo_view_sha256" in envelope
        ):
            raise ReceiptVerificationError(path, "blind_problem_brief input carries a mismatched leaf_projection envelope")
    elif isinstance(envelope, dict) and (
        envelope.get("leaf_projection") in (_projections.PROJECTION_BLIND_PROBLEM_BRIEF, _projections.PROJECTION_FACT_RICH_NARRATIVE_BLIND)
        or "required_repo_view_sha256" in envelope
    ):
        raise ReceiptVerificationError(path, "non-blind leaf carries a blind leaf_projection envelope")


class _DispatchOverrides(TypedDict, total=False):
    dispatch_budget: dict[str, Any] | None


def read_bound_leaf_task(
    supplied: dict, run: dict, leaf: dict, dispatch_round: Any, run_dir: Path, **overrides: Unpack[_DispatchOverrides],
) -> tuple[int, bytes]:
    """Read the authenticated task and bind its original parent, instance and dispatch round."""
    path = leaf["path"]
    try:
        _projections.require_projection_policy(run)
        _projections.admitted_acceptance_checklist(run)
        workflow_definitions.require_render_policy(run.get("render_policy"))
    except ValueError as error:
        raise ReceiptVerificationError(path, str(error)) from error
    request = supplied["request"]
    eff_budget = _effective_budget_for_leaf(run, leaf, **overrides)
    inventory = request.get("attachment_inventory")
    if inventory is not None and (
        supplied.get("inventory_root") != str(run_dir) or inventory["manifest_sha256"] != run["manifest_digest"]
    ):
        raise ReceiptVerificationError(path, "attachment inventory differs from its original Autopilot parent")
    verify_operator_evidence(run, request, path)
    try:
        task = read_regular_bytes(
            Path(supplied["path"]) / "task.txt", max_bytes=request["max_prompt_bytes"], reject_symlink_ancestors=True,
        )
    except (FileNotFoundError, ValueError) as error:
        raise ReceiptVerificationError(path, f"original frozen task could not be read: {error}") from error
    if hashlib.sha256(task).hexdigest() != request["task_sha256"]:
        raise ReceiptVerificationError(path, "frozen task SHA-256 mismatch")
    if type(run.get("round")) is not int or type(dispatch_round) is not int or not 1 <= dispatch_round <= run["round"]:
        raise ReceiptVerificationError(path, "has no valid original dispatch round")
    _verify_task_envelope(supplied.get("leaf_envelope"), run, leaf, dispatch_round, eff_budget)
    max_rounds = int(eff_budget["max_rounds"])
    header = ("\n".join(task_header(run, leaf, dispatch_round, max_rounds=max_rounds)) + "\n").encode("utf-8")
    legacy_header = (
        "\n".join(task_header(run, leaf, dispatch_round, max_rounds=max_rounds, legacy=True)) + "\n"
    ).encode("utf-8")
    shared_size = request.get("shared_task_bytes")
    if type(shared_size) is not int or shared_size <= 0:
        raise ReceiptVerificationError(path, "frozen input lacks its shared task prefix")
    if not task.startswith(f"Project: {run['project']}\n".encode()):
        raise ReceiptVerificationError(path, "frozen task differs from its Autopilot parent, instance or dispatch round")
    if task.startswith(header, shared_size):
        if request.get("compact_sources") is not True:
            raise ReceiptVerificationError(path, "resource rendering differs from admission")
    elif task.startswith(legacy_header, shared_size):
        if bool(request.get("compact_sources")) != bool((run.get("admission") or {}).get("ledger_window")):
            raise ReceiptVerificationError(path, "resource rendering differs from admission")
    else:
        raise ReceiptVerificationError(path, "frozen task differs from its Autopilot parent, instance or dispatch round")
    return dispatch_round, task


def _result_document(state: State, run_id: str, digest: str, path: str) -> tuple[int, dict[str, Any]]:
    try:
        raw = read_regular_bytes(
            state.root / "runs" / run_id / "result.json", max_bytes=MAX_RESULT_BYTES, reject_symlink_ancestors=True,
        )
    except FileNotFoundError as error:
        raise ReceiptVerificationError(path, f"original result receipt is missing (result.json does not exist for {run_id})") from error
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ReceiptVerificationError(path, f"result receipt SHA-256 mismatch on disk for {run_id}")
    document = parse_json(raw.decode("utf-8"), "Original Agent result", finite=True, bounded=True)
    if not isinstance(document, dict):
        raise ReceiptVerificationError(path, "result receipt must decode to a JSON object")
    return len(raw), document


def _verified_input(observed: dict, run: dict, leaf: dict, node: dict) -> dict:
    path = leaf["path"]
    original = observed["run"]
    for name in ("input", "prompt", "result"):
        observation = observed[name]
        if not observation.get("available"):
            reason = observation.get("error", "unavailable")
            if observation.get("state") == "unknown":
                raise OSError(f"Leaf {path} original {name} could not be read: {reason}")
            raise ReceiptVerificationError(path, f"failed independent agent_runs.inspect_run verification of {name}: {reason}")
    supplied = observed["input"]
    request = supplied["request"]
    instance = next((item for item in supplied["composition"]["instances"] if item["path"] == path), {})
    if (
        original.get("id") != node["last_run_id"] or original.get("project") != run["project"]
        or original.get("status") != "succeeded" or original.get("role") != leaf["role"]
        or original.get("input_digest") != node["last_input_digest"] or supplied["digest"] != node["last_input_digest"]
        or original.get("result_sha256") != node["output_sha256"] or observed["result"]["sha256"] != node["output_sha256"]
        or request.get("instance") != path or request.get("preview_sha256") != run["preview_sha256"]
        or instance.get("kind") != "agent" or instance.get("ref") != leaf["ref"]
        or instance.get("response_contract") != leaf.get("response_contract")
    ):
        raise ReceiptVerificationError(path, f"failed independent agent_runs.inspect_run verification ({node['last_run_id']})")
    return supplied


def _inspect_original(state: State, project: str, run_id: str, path: str) -> dict:
    try:
        return run_inspection.inspect_run(state, project, run_id)
    except (agent_sources.RunNotFound, agent_sources.ArtifactIdentityError, FileNotFoundError) as error:
        raise ReceiptVerificationError(path, f"original Agent receipt could not be verified: {error}") from error
    except ValueError as error:
        # The native reader reports a mismatched record kind as an ordinary ValueError.
        if agent_sources.record(state, project, run_id).get("kind") != "composition-agent-run":
            raise ReceiptVerificationError(path, "original record is not a composition Agent run") from error
        raise


def completed_node(run: dict, path: str) -> dict:
    node = run["node_states"].get(path)
    if not isinstance(node, dict) or node.get("status") != "completed":
        raise ReceiptVerificationError(path, "is missing its completed leaf receipt")
    run_id = node.get("last_run_id")
    if not isinstance(run_id, str) or not _AGENT_RUN_ID.fullmatch(run_id):
        raise ReceiptVerificationError(path, "has missing or invalid agent_run_id")
    for field in ("last_input_digest", "output_sha256"):
        if not isinstance(node.get(field), str) or not _SHA256.fullmatch(node[field]):
            raise ReceiptVerificationError(path, f"has missing or invalid {field}")
    return node


def requires_candidate_repo_view(run: dict[str, Any], leaf: dict[str, Any]) -> bool:
    """Require an intact read-only candidate snapshot for mandatory loop reviewers."""
    return (
        _views.is_candidate_reviewer(run, leaf)
        and leaf.get("review_requirement") == "required"
        and "workspace" in (leaf.get("permissions") or {}).get("read", ())
    )


def requires_repo_view(run: dict[str, Any], leaf: dict[str, Any]) -> bool:
    """Return True when this leaf must receive an intact read-only repository view."""
    return (
        requires_candidate_repo_view(run, leaf)
        or _projections.effective_run_projection(run, leaf).mode == _projections.PROJECTION_FACT_RICH_NARRATIVE_BLIND
    )


def _verify_spilled_upstream_sources(state: State, path: str, spilled_upstream: list[dict[str, Any]] | None) -> None:
    for item in spilled_upstream or ():
        try:
            _, document = _result_document(state, item["run_id"], item["result_sha256"], item["instance"])
        except ReceiptVerificationError as error:
            raise ReceiptVerificationError(path, f"spilled upstream source could not be verified: {error}") from error
        except (ValueError, RecursionError, FileNotFoundError) as error:
            raise ReceiptVerificationError(path, f"spilled upstream source could not be verified: {error}") from error
        text = response_text(document)
        if text is None:
            raise ReceiptVerificationError(path, f"spilled upstream {item['instance']} has no original response body")
        raw = text.encode("utf-8")
        if len(raw) != item["size"] or hashlib.sha256(raw).hexdigest() != item["sha256"]:
            raise ReceiptVerificationError(path, f"spilled upstream {item['instance']} differs from its original response bytes")


def _verify_telemetry_evidence(observed: dict[str, Any], run_id: str, path: str, tool: Any) -> bool:
    if "telemetry" not in observed:
        return False
    telemetry = observed["telemetry"]
    if (
        not isinstance(telemetry, dict)
        or telemetry.get("attempt_id") != run_id
        or telemetry.get("source") != tool
        or "error" in telemetry
    ):
        raise ReceiptVerificationError(path, "sealed adapter telemetry is corrupt or contradicts recorded backend")
    return True


def _verify_timing_evidence(state: State, observed: dict[str, Any], run_id: str, path: str, tool: Any) -> bool:
    timing = observed.get("stage_timing")
    if not isinstance(timing, dict):
        return False
    state_val = timing.get("state")
    if timing.get("available") is True:
        if timing.get("backend") != tool:
            raise ReceiptVerificationError(path, "recorded stage timing backend contradicts recorded backend")
        return True
    if state_val not in ("not_recorded", "write_failed"):
        raise ReceiptVerificationError(path, f"stage timing receipt is corrupt or mismatched ({state_val})")
    if os.path.lexists(state.root / "runs" / run_id / "stage-timing.json"):
        raise ReceiptVerificationError(
            path, "stage-timing.json exists on disk but SQLite stage_timing evidence is unavailable",
        )
    return False


def _verify_backend_evidence(
    state: State,
    observed: dict[str, Any],
    leaf_identity: tuple[str, str],
) -> None:
    run_id, path = leaf_identity
    binding = observed["run"].get("binding")
    tool = binding.get("tool") if isinstance(binding, dict) else None
    has_telemetry = _verify_telemetry_evidence(observed, run_id, path, tool)
    has_timing = _verify_timing_evidence(state, observed, run_id, path, tool)
    if not (has_telemetry or has_timing):
        raise ReceiptVerificationError(
            path, "pinned run receipt lacks verified backend telemetry or stage_timing evidence",
        )
