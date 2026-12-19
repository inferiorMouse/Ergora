"""Bind review workflow and dispatch scope to the prior receipts and candidate packet."""

import re
from dataclasses import dataclass

from ergora.autopilot.attempts import _agent_receipts, _completion
from ergora.autopilot.inputs import _admission, _provenance, _review_rotation
from ergora.autopilot.policy._types import StartOptions
from ergora.autopilot.prompts import _tasks
from ergora.autopilot.state import _store
from ergora.definitions import workflows
from ergora.review import findings, ledger, packets, tiering
from ergora.storage.assets import without_publication_recovery
from ergora.storage.state import State


@without_publication_recovery()
def _verified_context(state: State, prior: dict) -> dict:
    """Rebuild observations from original Agent results and verify the full ledger before use."""
    directory = _store.run_dir(state, prior["run_id"])
    report = _completion.review_report(prior)
    checked = workflows.inspect_manifest(directory / "manifest", material=True)
    leaves = _admission.bind_frozen_review_requirements(directory, prior, complete=True, checked=checked)
    receipts = []
    leaves = _completion.report_leaves(prior, leaves, report=report)
    for leaf in leaves:
        original = _agent_receipts.verify_agent_leaf(state, prior, leaf)
        _tasks.verify_opening_rendering(original.task, prior, leaf,
            _tasks.OpeningAttempt(original.dispatch_round, original.receipt["agent_run_id"]), original.supplied_input["request"])
        receipts.append(original.receipt)
    _completion.verify_report_reviewer_verdicts(prior, report, {leaf["path"]: leaf for leaf in leaves}, receipts)
    _provenance.verify_report_review_provenance(directory, prior, report, receipts)
    rounds = report["review_ledger"]["rounds"]
    combined = _completion.carried_adjudications(directory, prior, rounds)
    # Include carried reviewers from the original graph without expanding every archived observation.
    contract = tiering.review_contract(prior, checked["composition"]["instances"])
    return {"prior_review": rounds, "prior_review_contract": contract,
            **({"prior_adjudications": combined} if combined else {})}


def verified_review_history(state: State, prior: dict) -> tuple[list[dict], list[dict]]:
    context = _verified_context(state, prior)
    return context["prior_review"], context.get("prior_adjudications", [])


def _prior_context(state: State, opts: StartOptions, config: dict) -> dict:
    run_id = opts.prior_review
    if run_id is None:
        return {}
    _, prior = _store.load_run_state(state, run_id)
    if (not findings.engineering(prior["workflow"])
            or prior["project"] != config["project"] or opts.review_packet is None
            or prior["status"] not in ("awaiting_acceptance", "completed", "aborted")):
        raise ValueError("Select a settled engineering review of the same project and a new packet")
    return _verified_context(state, prior)


def validate_candidate(config: dict, graph: dict, context: dict, expected_digest: str | None) -> None:
    if expected_digest and context["review_packet"]["packet_sha256"] != expected_digest:
        raise ValueError("Review packet changed during workflow selection")
    if not findings.engineering(graph) or "review_packet" not in context:
        return
    current = ledger.candidate({**context, "repo_view": config["inputs"].get("repo_view", {})})
    ledger.validate_candidate(context.get("prior_review", ()), current)


@dataclass
class ReviewSelection:
    context: dict
    packet_digest: str | None
    workflow_id: str | None
    diagnostics: list[dict]

    def active_leaves(self, run: dict) -> list[dict]:
        leaves = run["leaves"]
        if not self.context.get("prior_review"):
            return leaves
        if not findings.engineering(run["workflow"]):
            raise ValueError("Select a settled engineering review of the same project and a new packet")
        if self.workflow_id is None:
            owners = {leaf["path"] for leaf in leaves if leaf["role"] == "reviewer"}
            tiering.required_reviewers(self.context, owners, run["workflow"])
            self.diagnostics.append(tiering.diagnostic("review_targeted_full", "Running all review axes",
                                                       "custom workflow"))
            return leaves
        plan, diagnostics = _review_rotation.targeted_plan(run, leaves, self.context)
        self.diagnostics.extend(diagnostics)
        if carried := plan["carried_review_axes"]:
            run["admission"]["carried_review_axes"] = carried
        return [leaf for leaf in leaves if leaf["path"] in plan["active_paths"]]


def _bundled_options(config: dict, presets: dict, installed: list[dict]) -> tuple[str, str] | None:
    name, version, routing = config["workflow"], config["workflow_version"], config["routing"]
    preset = presets.get(tiering.ENGINEERING_PRESET, {})
    tier, triage = routing.get("review_tier", "auto"), routing.get("triage_prepass", "auto")
    if name == tiering.ENGINEERING_PRESET:
        return tier, triage
    ref = next((item for item in preset.get("workflows", ()) if item["id"] == name), None)
    if ref is None or version not in (None, ref["version"]):
        return None
    # An unpinned installed ID must resolve to its actual version or report ambiguity.
    if version is None and any(item["id"] == name and item["version"] != ref["version"] for item in installed):
        return None
    if tier == "auto":
        tier = "small" if name == tiering.COMPACT_WORKFLOW_ID else "full"
    if triage == "auto":
        triage = "on" if name == tiering.TRIAGED_WORKFLOW_ID and tier == "full" else "off"
    return tier, triage


def skill_hints(preset: str | None, context: dict, leaves: list[dict], selections: dict) -> list[dict]:
    """Suggest relevant bundled Skills without changing the frozen selection or reviewer obligations."""
    paths = {leaf["path"] for leaf in leaves}
    text = " ".join(filter(None, [context.get("goal"), context.get("task_text"), (context.get("task_file") or {}).get("text"),
                                  *context.get("review_packet", {}).get("changed_paths", [])])).lower().replace("_", " ")
    hints = []

    def suggest(path, skill, reason):
        if path in paths and skill not in selections.get(path, ()):
            hints.append({"code": "leaf_skill_recommended", "severity": "info",
                          "message": f"{reason}. Consider --leaf-skill {path}={skill}."})

    if preset == "ergora-design-council":
        suggest("root/composition", "ergora-design-rfc-review", "Review design alternatives and interface changes")
    elif preset == "evidence-report" and re.search(r"optimi[sz]|throughput|latency|profiling|benchmark|优化|吞吐", text):
        suggest("root/author", "ergora-optimization-report", "Compare optimization trials and evidence")
    elif preset == tiering.ENGINEERING_PRESET:
        paired = "root/correctness-and-tests" in paths
        if re.search(r"\brfcs?\b|design proposal|设计评审", text):
            suggest("root/structure-and-quality" if paired else "root/architecture",
                    "ergora-design-rfc-review", "Review the RFC against its callers")
        target = "root/correctness-and-tests" if paired else "root/correctness"
        if re.search(r"pre[ -]?train|预训练", text):
            suggest(target, "ergora-pretraining-reviewer", "Check pretraining updates and recovery")
        if re.search(r"post[ -]?train|fine[ -]?tun|\b(?:sft|rlhf|dpo|ppo|grpo|rollouts?)\b|后训练|微调", text):
            suggest(target, "ergora-posttraining-reviewer", "Check posttraining objectives and sampling")
    return hints


def select(state: State, config: dict, opts: StartOptions, presets: dict, installed: list[dict]) -> ReviewSelection:
    context = _prior_context(state, opts, config)
    routing = config["routing"]
    selection = _bundled_options(config, presets, installed)
    if selection is None:
        if any(routing.get(key, "auto") != "auto" for key in tiering.REVIEW_OPTIONS):
            raise ValueError("Review selection options require the bundled engineering-review preset")
        return ReviewSelection(context, None, None, [])
    material = packets.read(opts.review_packet) if opts.review_packet else {}
    packet = material.get("packet")
    plan, diagnostics = tiering.select_review_plan(
        packet, review_tier=selection[0], triage_prepass=selection[1],
        prior_rounds=context.get("prior_review", ()),
        security_skill_selected=any("ergora-security-review" in ids for ids in config.get("leaf_skills", {}).values()),
    )
    if opts.prior_review is None and routing.get("re_review_mode", "auto") != "auto":
        diagnostics.append(tiering.diagnostic("review_re_review_mode_ignored", "Ignoring --re-review-mode",
                                              "no --prior-review supplied"))
    return ReviewSelection(context, material.get("packet_sha256"), plan["workflow_id"], diagnostics)
