"""Milestone cadence and public evaluation suite rules for RSI."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path
from typing import Any, Literal

from ergora.definitions import bundles, workflows
from ergora.improvement import evaluation, retrospectives, template_forge_eval
from ergora.storage.assets import (
    canonical_json_bytes,
    canonical_sha256,
    check_input_path,
    fsync_directory,
    inventory_tree,
    read_raw,
    write_immutable_record,
)
from ergora.storage.state import State, file_lock

RsiTrigger = Literal["per_deliverable_milestone"]

PROPOSER_INACTIVITY_SECONDS = 300


@dataclass(frozen=True)
class RsiCadencePolicy:
    """Bounded cadence and evaluation suite rules for RSI retrospectives."""

    trigger: RsiTrigger = "per_deliverable_milestone"
    max_reviews_per_milestone: int = 1
    require_disjoint_repositories: bool = True

    def __post_init__(self) -> None:
        if self.trigger != "per_deliverable_milestone":
            raise ValueError(f"Unsupported RSI trigger mode: {self.trigger!r}")
        if (
            not isinstance(self.max_reviews_per_milestone, int)
            or isinstance(self.max_reviews_per_milestone, bool)
            or self.max_reviews_per_milestone < 1
        ):
            raise ValueError("max_reviews_per_milestone must be an integer >= 1")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "trigger": self.trigger,
            "max_reviews_per_milestone": self.max_reviews_per_milestone,
            "require_disjoint_repositories": self.require_disjoint_repositories,
        }


def check_milestone_rsi_admission(
    milestone_id: str,
    *,
    completed_milestones: Sequence[str],
    recorded_reviews: Sequence[Mapping[str, Any]],
    policy: RsiCadencePolicy | None = None,
) -> dict[str, Any]:
    """Authorize at most ``policy.max_reviews_per_milestone`` RSI reviews for a completed milestone."""
    active_policy = policy or RsiCadencePolicy()
    if not isinstance(milestone_id, str) or not milestone_id.strip():
        raise ValueError("milestone_id must be a non-empty string")
    clean_id = milestone_id.strip()
    completed_set = {item.strip() for item in completed_milestones if isinstance(item, str) and item.strip()}
    prior = sum(
        1
        for row in recorded_reviews
        if isinstance(row.get("milestone_id"), str) and row["milestone_id"].strip() == clean_id
    )
    if clean_id not in completed_set:
        return {
            "admitted": False,
            "milestone_id": clean_id,
            "prior_reviews": prior,
            "reason": f"Milestone {clean_id!r} is not marked completed; RSI runs only after deliverable completion",
        }
    if prior >= active_policy.max_reviews_per_milestone:
        return {
            "admitted": False,
            "milestone_id": clean_id,
            "prior_reviews": prior,
            "reason": (
                f"Milestone {clean_id!r} already reached its RSI cadence cap "
                f"({prior}/{active_policy.max_reviews_per_milestone})"
            ),
        }
    return {
        "admitted": True,
        "milestone_id": clean_id,
        "prior_reviews": prior,
        "policy": active_policy.to_dict(),
        "reason": f"Admitted RSI review #{prior + 1} for completed milestone {clean_id!r}",
    }


def validate_disjoint_public_suite(manifest: Mapping[str, Any], *, policy: RsiCadencePolicy | None = None) -> dict:
    return evaluation.validate_disjoint_cases(manifest, require_repo=(policy or RsiCadencePolicy()).require_disjoint_repositories)


@dataclass
class ObserverBudget:
    """A single active-time and provider-token allowance shared by observation and both replays."""

    deadline: float
    tokens: int
    wall_cap: float | None = None
    deployment: dict = field(default_factory=dict)
    verified_deployments: dict = field(default_factory=dict)

    def pin_deployment(self, pins: dict) -> None:
        self.deployment = dict(pins)
        self.verified_deployments.clear()

    @classmethod
    def from_task(cls, wall_seconds, tokens, wall_share, cost_share):
        for share in (wall_share, cost_share):
            if type(share) not in (int, float) or not 0 < share <= 1:
                raise ValueError("Explicit wall and cost shares must be greater than zero and at most one")
        if type(tokens) is not int or tokens <= 0:
            raise ValueError("Original provider token cost is incomplete")
        if type(wall_seconds) not in (int, float) or not math.isfinite(wall_seconds) or wall_seconds <= 0:
            raise ValueError("Original task wall time is incomplete")
        cap = wall_seconds * wall_share
        budget = cls(time.monotonic() + cap, int(tokens * cost_share), cap)
        budget.remaining()
        return budget

    def remaining(self, *, require_tokens: bool = True) -> float:
        """An exact final spend permits offline validation and commit, never another invocation."""
        seconds = self.deadline - time.monotonic()
        if seconds <= 0 or self.tokens < (1 if require_tokens else 0):
            raise ValueError("Retrospective wall or cost cap exhausted")
        return min(seconds, self.wall_cap) if self.wall_cap is not None else seconds

    def reserve(self, tokens: int):
        self.remaining()
        if type(tokens) is not int or not 0 < tokens <= self.tokens:
            raise ValueError("Retrospective cost cap cannot fund the frozen replay leaf allowance")
        self.tokens -= tokens
        return ObserverBudget(self.deadline, tokens, self.wall_cap, self.deployment, self.verified_deployments)

    def invoke(self, send, request: dict) -> dict:
        # The trusted data-only transport owns metering and enforces the total request cap.
        deployment = self.deployment if request.get("operation") == "replay-leaf" else {}
        reply = send({**request, **deployment, "max_total_tokens": self.tokens, "timeout_seconds": self.remaining()})
        if deployment:
            if not isinstance(reply, dict) or any(reply.get(k) != v for k, v in deployment.items()):
                raise ValueError("Metered reply differs from the pinned model revision, reasoning mode or effort")
            self.verified_deployments[request["instance"]] = deployment
            reply = {k: v for k, v in reply.items() if k not in deployment}
        if not isinstance(reply, dict) or set(reply) != {"response", "tokens"} or type(reply["tokens"]) is not int:
            raise ValueError("Incomplete data-only service cost receipt")
        if not 0 < reply["tokens"] <= self.tokens or not isinstance(reply["response"], dict):
            raise ValueError("Invalid data-only service response or token cost")
        self.tokens -= reply["tokens"]
        if time.monotonic() >= self.deadline:
            raise ValueError("Retrospective wall or cost cap exhausted")
        return reply["response"]


def _observer_rows(owner: Path) -> list[dict]:
    # A durable append intent owns the tail, which can still be partially written.
    pending = owner / "pending.json"
    intent = json.loads(pending.read_bytes()) if pending.exists() else None
    ledger = owner / "observer-results.jsonl"
    rows = []
    if ledger.exists():
        with ledger.open("rb") as stream:
            lines = stream if intent is None else stream.read(intent["offset"]).splitlines()
            rows = [bundles.parse_json(line.decode(), "Observer result") for line in lines]
    if intent is not None:
        rows.append(intent["row"])
    return rows


def _finish_append(state: State, owner: Path) -> dict | None:
    """Complete the single committed selection even after a short append or a lost reply."""
    pending = owner / "pending.json"
    if not pending.exists():
        return
    intent = json.loads(pending.read_bytes())
    row = intent["row"]
    _confirm_replay_selection(owner, row)
    if row["verdict"] == "promote" and "frozen_incumbent" not in row:
        # Selection is committed by the ledger. Finish the immutable import first, including on recovery.
        ref = row["selected_digest"]
        library = workflows.library(state.root)
        existing = library.lookup(row["workflow"], row["version"])
        if existing is not None and existing["digest"] != ref:
            row.update(verdict="no-change", reason="Immutable workflow version already has different content",
                       selected_digest=row["snapshot"])
            del row["version"]
            row.pop("replay_selection")
        else:
            staged = workflows.library(owner / row["replay_selection"]["path"] / "assets")
            bundle = staged.get(row["workflow"], row["version"])
            path = Path(bundle["path"])
            _, _, directories = inventory_tree(path, max_directories=500, max_depth=32)
            library.import_bundle(path, expected_digest=ref, expected_directories=directories)
            _confirm_installed(state, owner, row)
    data = canonical_json_bytes(row) + b"\n"
    with (owner / "observer-results.jsonl").open("a+b") as stream:
        if os.fstat(stream.fileno()).st_nlink != 1 or stream.seek(0, os.SEEK_END) < intent["offset"]:
            raise ValueError("Observer ledger changed since the publication receipt")
        stream.seek(intent["offset"])
        tail = stream.read()
        if not data.startswith(tail) or stream.tell() != intent["offset"] + len(tail):
            raise ValueError("Observer ledger differs from the committed publication receipt")
        stream.write(data[len(tail):])
        stream.flush()
        os.fsync(stream.fileno())
    fsync_directory(owner)
    pending.unlink()
    fsync_directory(owner)
    return row


def _record(state: State, owner: Path, row: dict, budget: ObserverBudget | None = None) -> dict:
    ledger = owner / "observer-results.jsonl"
    offset = ledger.stat().st_size if ledger.exists() else 0
    def commit():
        write_immutable_record(owner / "pending.json", {"offset": offset, "row": row})
    if row["verdict"] == "promote":
        # Bind the durable selection to the incumbent under the ordinary immutable library writer lock.
        if budget is None:
            raise RuntimeError("Promoting a proposal requires an active budget clock")
        try:
            with file_lock(state.root / ".workflow-definitions.lock", timeout=budget.remaining(require_tokens=False)):
                selected = _best(state, owner, row)
                if selected != row["snapshot"]:
                    row["selected_digest"] = selected
                    raise ValueError("Incumbent changed before publication")
                _certify_replay_selection(owner, row)
                budget.remaining(require_tokens=False)
                commit()
        except (ValueError, BlockingIOError) as error:
            row.update(verdict="no-change", selected_digest=_best(state, owner, row),
                       reason=str(error))
            del row["version"]
            row.pop("replay_selection", None)
            commit()
    else:
        commit()
    result = _finish_append(state, owner)
    if result is None:
        raise RuntimeError("Appended retrospective proposal record was not returned")
    return result


_WINNER_LABEL = {"proposed": "candidate", "simplified": "simplified"}


def _source_pin(document, proposal) -> dict:
    return {"project": document["project"], "run": document["run"], "proposal": proposal,
            "snapshot": document["snapshot"], "manifest_sha256": document["baseline_sha256"],
            "leaf_projections": document["leaf_projections"]}


def _check_trial(document: dict, proposal: str, report: dict) -> None:
    receipts = report["receipts"]
    if (report["source"] != _source_pin(document, proposal) or report["suite_sha256"] != document["suite"]
            or report["oracle_sha256"] != document["oracle_sha256"]
            or receipts["baseline"]["manifest_sha256"] != document["baseline_sha256"]
            or receipts["baseline"]["tree_sha256"] != document["baseline_tree_sha256"]
            or ("simplified" in receipts) != ("simplified" in document)):
        raise ValueError("Trial differs from the reserved proposal, suite or baseline")
    for label in _WINNER_LABEL.values():
        if label in document:
            arm = receipts[label]
            if (arm["root"] != document[label] or arm["manifest_sha256"] != document[label + "_sha256"]
                    or arm["tree_sha256"] != document[label + "_tree_sha256"]):
                raise ValueError("Trial manifest differs from the exact reserved arm")


def _selection_inputs(owner: Path, row: dict) -> tuple[dict, Path, Path]:
    proposal = row["proposal"]
    if not re.fullmatch("[a-f0-9]{64}", proposal) or row.get("winner_arm") not in _WINNER_LABEL:
        raise ValueError("Invalid archived replay proposal or winner")
    document = _read_reserved_proposal(owner, proposal, row["project"])
    _check_verify_retry(row, document, proposal, row["verification"])
    scratch = owner / (proposal + "-replay")
    archive = check_input_path(scratch / "trial" / "ablation.json", owner)
    if row["ablation"]["path"] != archive.relative_to(owner).as_posix():
        raise ValueError("Selected archive path differs from the reserved trial")
    return document, check_input_path(scratch / "suite.json", owner), archive


def _certify_replay_selection(owner: Path, row: dict) -> None:
    """Only current evaluators may authorize a new durable selection."""
    document, suite, archive = _selection_inputs(owner, row)
    report = evaluation.ablation_report(suite, archive, row["ablation"]["sha256"])
    _check_trial(document, row["proposal"], report)
    label = _WINNER_LABEL[row["winner_arm"]]
    expected = _selection_receipt(owner, archive, label, report)
    if (not report["eligible"] or report["winner_arm"] != row["winner_arm"]
            or report["comparative_verdict"] != row["comparative_verdict"] or report["deltas"] != row["deltas"]
            or row.get("replay_selection") != expected):
        raise ValueError("Selected replay manifest or verdict differs from the authenticated winning revision")
    for name in ("baseline", *_WINNER_LABEL.values()):
        if name in report["receipts"] and row.get(name + "_replay") != _arm_receipt(owner, archive, name, report):
            raise ValueError("Selected replay differs from its measured case receipts")
    write_immutable_record(archive.parent / "promotion.json", {
        "selection_sha256": canonical_sha256(row), "suite_sha256": report["suite_sha256"],
        "evaluator_sha256": report["evaluator_sha256"], "oracle_sha256": report["oracle_sha256"]})


def _confirm_replay_selection(owner: Path, row: dict) -> None:
    """Recover an already committed decision, including an interrupted ledger append."""
    if row["verdict"] != "promote":
        return
    document, suite, archive = _selection_inputs(owner, row)
    certificate = bundles.parse_json(read_raw(archive.parent / "promotion.json").decode(), "Promotion receipt", finite=True)
    if (certificate["selection_sha256"] != canonical_sha256(row) or certificate["suite_sha256"] != document["suite"]
            or certificate["oracle_sha256"] != document["oracle_sha256"]):
        raise ValueError("Historical promotion receipt differs from the original winning selection")
    comparisons = evaluation.verify_promotion_archive(suite, archive, row["ablation"]["sha256"], certificate)
    label = _WINNER_LABEL[row["winner_arm"]]
    if row["replay_selection"]["counterfactuals"] != comparisons.get(label, {}):
        raise ValueError("Historical selection differs from the winning counterfactual archives")


def _selection_receipt(owner, archive, label, report) -> dict:
    arm = report["arms"][label]
    samples = {"replay": arm, "repeat": arm.get("repeat", {})}
    return {"path": (archive.parent / label / "manifest").relative_to(owner).as_posix(),
            "sha256": report["receipts"][label]["manifest_sha256"],
            "tree_sha256": report["receipts"][label]["tree_sha256"],
            "archive_sha256": report["archive_sha256"], "winner_arm": report["winner_arm"],
            "comparative_verdict": report["comparative_verdict"],
            "counterfactuals": {name: sample["counterfactuals"] for name, sample in samples.items() if "counterfactuals" in sample}}


def _arm_receipt(owner, archive, label, report) -> dict:
    return {"path": (archive.parent / label / "replay" / "result.json").relative_to(owner).as_posix(),
            "sha256": report["receipts"][label]["replay_sha256"]}


def _confirm_installed(state: State, owner: Path, row: dict) -> None:
    """Rebuild the selected composition from installed definitions and the evaluated consumer Skills."""
    if row["verdict"] != "promote" or "frozen_incumbent" in row:
        return
    path = owner / row["replay_selection"]["path"]
    selected = workflows.inspect_manifest(path, include_inventory=True, material=True)
    if selected["digest"] != row["replay_selection"]["sha256"]:
        raise ValueError("Published manifest differs from the measured winner")
    skills = path / "assets/leaf-skills" if selected["composition"].get("leaf_skills") else None
    with tempfile.TemporaryDirectory() as tmp:
        actual = Path(tmp) / "installed"
        workflows.prepare_manifest(state.root, row["workflow"], row["version"], selected["manifest"]["grant"],
                                   actual, leaf_skill_root=skills)
        verified = workflows.inspect_manifest(actual, include_inventory=True)
    if evaluation.workflow_arm_pin(verified) != evaluation.workflow_arm_pin(selected):
        raise ValueError("Installed workflow or dependency tree differs from the measured winner")


def _best(state: State, owner: Path, selection: dict) -> str:
    workflow = selection["workflow"]
    for row in reversed(_observer_rows(owner)):
        if row["workflow"] == workflow and row["verdict"] == "promote":
            _confirm_replay_selection(owner, row)
            if "frozen_incumbent" in row:
                return row["selected_digest"]
            _confirm_installed(state, owner, row)
            break  # The ordinary library writer can install a newer immutable version.
    installed = [d for d in workflows.library(state.root).documents() if d["definition"]["id"] == workflow]
    if not installed:
        if selection.get("frozen_incumbent") == selection["snapshot"]:
            return selection["snapshot"]
        raise ValueError("Workflow has no installed incumbent")
    return max(installed, key=lambda d: tuple(map(int, d["definition"]["version"].split("."))))["digest"]


def _receipt(run, snapshot, suite, workflow, selected) -> dict:
    return {"milestone_id": run, "run": run, "snapshot": snapshot, "suite": suite, "workflow": workflow,
            "proposal": None, "patch": None, "baseline_replay": None, "candidate_replay": None, "deltas": None,
            "selected_digest": selected, "verdict": "no-change"}


def _owner(state, project):
    state.project(project)
    owner = state.root / "retrospectives" / hashlib.sha256(project.encode()).hexdigest()
    check_input_path(owner / "observer-results.jsonl", state.root)
    owner.mkdir(mode=0o700, parents=True, exist_ok=True)
    return owner


def _recover_observation(state, owner, run, attempt, rows) -> dict | None:
    prior = next((r for r in rows if r["run"] == run), None)
    if prior:
        _confirm_replay_selection(owner, prior)
        _confirm_installed(state, owner, prior)
        return prior
    proposal_file = attempt / "proposal.json"
    if proposal_file.exists():
        result = json.loads(proposal_file.read_bytes())
        write_immutable_record(owner / (result["proposal"] + ".json"), result)
        return result
    reservation = attempt / "reservation.json"
    if reservation.exists():
        original = json.loads(reservation.read_bytes())
        original["selected_digest"] = _best(state, owner, original)
        return _record(state, owner, {**original, "reason": "Reserved observer invocation has no confirmed reply"})
    return None


def _observer_patches(response, run, snapshot, budget) -> dict:
    if (response.keys() - {"simplified_patch"} != {"run", "snapshot", "patch"}
            or response["run"] != run or response["snapshot"] != snapshot):
        raise ValueError("Observer response differs from its run, snapshot or patch contract")
    budget.remaining()
    if response["patch"] is None:
        raise ValueError("Observer proposed no change")
    patches = {"candidate": response["patch"]}
    if "simplified_patch" in response:
        patches["simplified"] = response["simplified_patch"]
    if not all(isinstance(patch, dict) for patch in patches.values()):
        raise ValueError("Expected one change set per proposed arm")
    return patches


def _check_observer_admission(row, telemetry, checked, spec, rows) -> None:
    if row["selected_digest"] != row["snapshot"]:
        raise ValueError("Stale selected workflow head")
    evaluation.replay_graph(checked, spec, projections=telemetry["leaf_projections"])
    admission = check_milestone_rsi_admission(row["run"], completed_milestones=[telemetry["run"]], recorded_reviews=rows)
    if not admission["admitted"]:
        raise ValueError(admission["reason"])


def observe(state: State, project: str, run: str, snapshot: str, suite: Path, *, wall_share: float, cost_share: float,  # noqa: PLR0913, RUF100 - public call signature
            read, send) -> dict:
    owner = _owner(state, project)
    attempt = owner / hashlib.sha256(run.encode()).hexdigest()
    with file_lock(owner / ".lock"):
        _finish_append(state, owner)
        rows = _observer_rows(owner)
        prior = _recover_observation(state, owner, run, attempt, rows)
        if prior is not None:
            return prior
        proposal_file = attempt / "proposal.json"
        reservation = attempt / "reservation.json"
        row = _receipt(run, snapshot, None, None, snapshot)
        try:
            started = time.monotonic()
            row["suite"] = evaluation.workflow_suite_digest(suite)
            suite_digest, spec = evaluation.workflow_suite(suite, row["suite"])
            row["workflow"] = spec["workflow"]
            telemetry, checked = retrospectives.observer_source(state, project, run, snapshot, spec, read)
            if "frozen_incumbent" in telemetry:
                row["frozen_incumbent"] = snapshot
            row["selected_digest"] = _best(state, owner, row)
            _check_observer_admission(row, telemetry, checked, spec, rows)
            # Only metered Agent calls fund data-only inference. A Job contributes no allowance.
            tokens = telemetry.get("agent_tokens", telemetry["tokens"])
            budget = ObserverBudget.from_task(telemetry["wall_seconds"], tokens, wall_share, cost_share)
            budget.deadline = started + telemetry["wall_seconds"] * wall_share
            budget.remaining()
            source = Path(telemetry["manifest"])
            source_sha = canonical_sha256(telemetry)
            source_policy = dict(telemetry["leaf_projections"])
            files = retrospectives.read_baseline_files(source, checked["inventory"])
            request = {"operation": "observe", "run": run, "snapshot": snapshot, "telemetry": {
                       k: v for k, v in telemetry.items() if k != "manifest"}, "files": files, "history": rows,
                       "editable_text": spec.get("editable_text", []), "optional_nodes": spec.get("optional_nodes", {}),
                       "response_contract": {"run": run, "snapshot": snapshot, "patch":
                           "null or one change set. Use {path,before,after}, {operation:add|remove,optional_node}, "
                           "{nodes,outputs} or {edits:[...]} under the frozen grant",
                           "simplified_patch": "optional separate change set against the same snapshot"}}
            if len(canonical_json_bytes(request)) > retrospectives.RESULT_LIMIT:
                raise ValueError("Complete observer input exceeds capacity")
            if attempt.exists():
                raise ValueError("Previous reserved observer invocation has no confirmed reply")
            evaluation.workflow_suite(suite, suite_digest)
            if _best(state, owner, row) != snapshot:
                raise ValueError("Incumbent changed during observer admission")
            attempt.mkdir()
            write_immutable_record(reservation, row)
            fsync_directory(owner)
            response = budget.invoke(send, request)
            patches = _observer_patches(response, run, snapshot, budget)
            document = {"project": project, "run": run, "snapshot": snapshot, "suite": suite_digest,
                        "leaf_projections": source_policy,
                        "oracle_sha256": template_forge_eval.workload_oracle_sha256(),
                        "baseline_sha256": checked["digest"], "baseline_tree_sha256": evaluation.workflow_arm_pin(checked)["tree_sha256"],
                        "telemetry": source_sha, "tokens": budget.tokens}
            for label, patch in patches.items():
                with tempfile.TemporaryDirectory(dir=attempt) as temp:
                    candidate = retrospectives.observer_candidate(state, source, Path(temp) / "assets", patch, spec,
                                                                  source=document)
                document["patch" if label == "candidate" else "simplified_patch"] = patch
                document[label] = candidate["manifest"]["root"]
                document[label + "_sha256"] = candidate["digest"]
                document[label + "_tree_sha256"] = evaluation.workflow_arm_pin(candidate)["tree_sha256"]
            if "frozen_incumbent" in row:
                document["frozen_incumbent"] = snapshot
            evaluation.workflow_suite(suite, suite_digest)
            if canonical_sha256(read(state, project, run, snapshot)) != document["telemetry"]:
                raise ValueError("Original run telemetry changed during observation")
            document["seconds"] = budget.remaining()
            sha = hashlib.sha256(canonical_json_bytes(document)).hexdigest()
            result = {"proposal": sha, **document}
            write_immutable_record(proposal_file, result)
        except retrospectives.SourcePolicyUnavailable:
            raise
        except (ValueError, OSError, KeyError, TypeError, RuntimeError) as error:
            return _record(state, owner, {**row, "reason": str(error)})
        write_immutable_record(owner / (sha + ".json"), result)
        return result


def _timing_repeats(results: dict, spec: dict) -> set[str]:
    repeats = set()
    for left, right in combinations(results, 2):
        if left.startswith("deletion-") or (right.startswith("deletion-") and left != "candidate"):
            continue
        a, b = results[left], results[right]
        if not a["reason"] and not b["reason"] and evaluation.timing_only(a["metrics"], b["metrics"], spec):
            repeats.update((left, right))
    return repeats


def _freeze_trial_inputs(directory, inputs, budget) -> dict:
    check_input_path(directory.absolute(), directory.absolute().parent)
    if any(directory.resolve().is_relative_to(path.resolve()) for path in inputs.values()):
        raise ValueError("Trial capture requires a new directory outside the input manifests")
    directory.mkdir(mode=0o700)
    manifests = {}
    for label, path in inputs.items():
        budget.remaining()
        original = workflows.inspect_manifest(path, include_inventory=True)
        frozen = directory / label / "manifest"
        shutil.copytree(path, frozen, symlinks=True)
        checked = workflows.inspect_manifest(frozen, material=True, include_inventory=True)
        if any(checked[key] != original[key] for key in ("digest", "directories")):
            raise ValueError("Workflow changed during trial capture")
        manifests[label] = checked
    return manifests


def _measure_trial_arms(manifests, arms, spec, measure) -> None:
    # A scheduled arm cannot disappear from the denominator after a capture or execution failure.
    results = {}
    if len(manifests) != len(arms):
        return
    for label in manifests:
        results[label] = measure(label, "replay")
        if not results[label]["complete"]:
            return
    repeats = _timing_repeats(results, spec)
    for label in reversed(manifests):
        if label in repeats and not measure(label, "repeat")["complete"]:
            return


def measure_template_trial(state: State, baseline: Path, candidate: Path, suite: Path, directory: Path,  # noqa: PLR0913, RUF100 - public call signature
                           replay, budget: ObserverBudget, limits: dict, *, tool_attempts: dict,
                           suite_sha256: str | None = None, source: dict | None = None, simplified: Path | None = None) -> dict:
    """Freeze all authorized arms before measuring them under the shared allowance."""
    suite_sha, spec = evaluation.workflow_suite(suite, suite_sha256)
    oracle_sha = template_forge_eval.workload_oracle_sha256()
    limits = evaluation.workflow_limits(spec, limits)
    if limits["max_leaf_tokens"] != spec["max_leaf_tokens"] or limits.get("endpoint") != spec.get("replay_endpoint"):
        raise ValueError("Measurement requires the suite's frozen replay limits and endpoint")
    inputs = {"baseline": baseline, "candidate": candidate}
    if simplified is not None:
        inputs["simplified"] = simplified
    manifests = _freeze_trial_inputs(directory, inputs, budget)
    limits["leaf_projections"] = evaluation.trial_inputs(manifests, spec, source)
    candidate = Path(manifests["candidate"]["path"])
    candidate_policy = retrospectives.arm_projections(manifests["candidate"]["composition"], limits["leaf_projections"])
    units = retrospectives.scheduled_probes(Path(manifests["baseline"]["path"]), candidate, spec, simplified=simplified is not None)
    arms = {label: evaluation.workflow_arm_pin(checked) for label, checked in manifests.items()}
    for i, unit in enumerate(units):
        label = f"deletion-{i}"
        try:
            budget.remaining()
            with tempfile.TemporaryDirectory(dir=directory) as temp:
                deletion = retrospectives.observer_candidate(state, candidate, Path(temp) / "assets", unit["patch"], spec,
                                                             source={"leaf_projections": candidate_policy})
                frozen = directory / label / "manifest"
                shutil.copytree(deletion["path"], frozen, symlinks=True)
            manifests[label] = {**deletion, "path": str(frozen)}
            arms[label] = evaluation.workflow_arm_pin(deletion)
        except (ValueError, OSError, KeyError, TypeError) as error:
            arms[label] = {"error": str(error)}

    measurements: set[tuple[str, str]] = set()

    def measure(label, sample):
        evaluation.workflow_suite(suite, suite_sha)
        result = evaluation.workflow_replay(Path(manifests[label]["path"]), spec, directory / label / sample,
                                            replay, budget, limits, tool_attempts=tool_attempts,
                                            source_composition=manifests["baseline"]["composition"], source=source,
                                            seen_measurements=measurements)
        arms[label][sample + "_sha256"] = result["ref"]
        return result

    _measure_trial_arms(manifests, arms, spec, measure)
    path = directory / "ablation.json"
    index = {"format": "workflow-ablation", "suite_sha256": suite_sha, "evaluator_sha256": spec["evaluator_sha256"],
             "source": source, "oracle_sha256": oracle_sha, "challengers": list(inputs)[1:], "limits": limits, "arms": arms,
             "units": [unit["selector"] for unit in units]}
    write_immutable_record(path, index)
    raw = read_raw(path, 1_048_576)
    if bundles.parse_json(raw.decode(), "Sealed ablation index") != index:
        raise ValueError("Ablation index changed during capture")
    return {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()}


def _prepare_arms(state, source, scratch, document, spec) -> dict:
    arms = {}
    for label, field_name in (("candidate", "patch"), ("simplified", "simplified_patch")):
        if field_name not in document:
            continue
        candidate = retrospectives.observer_candidate(state, source, scratch / label / "assets", document[field_name], spec,
                                                      source=document)
        if (candidate["manifest"]["root"] != document[label] or candidate["digest"] != document[label + "_sha256"]
                or evaluation.workflow_arm_pin(candidate)["tree_sha256"] != document[label + "_tree_sha256"]):
            raise ValueError("Candidate differs from the original reserved change set")
        arms[label] = candidate
    return arms


def _record_trial(row, document, archive, report):
    _check_trial(document, row["proposal"], report)
    owner = archive.parents[2]
    row.update(winner_arm=report["winner_arm"], comparative_verdict=report["comparative_verdict"],
               reason=report["reason"], deltas=report["deltas"],
               ablation={"path": archive.relative_to(owner).as_posix(), "sha256": report["archive_sha256"]})
    for name in ("baseline", *_WINNER_LABEL.values()):
        if "replay_sha256" in report["receipts"].get(name, {}):
            row[name + "_replay"] = _arm_receipt(owner, archive, name, report)
    if "recall" in report["arms"]["baseline"]:
        row["paired"] = {name: {k: arm[k] for k in ("recall", "false_alarm_rate")}
                         for name, arm in report["arms"].items() if "recall" in arm and not name.startswith("deletion-")}


def _confirm_source(state, document, read, suite):
    telemetry = read(state, document["project"], document["run"], document["snapshot"])
    if canonical_sha256(telemetry) != document["telemetry"]:
        raise ValueError("Source telemetry changed during replay")
    evaluation.workflow_suite(suite, document["suite"])


def _check_verify_retry(prior: dict, document: dict, proposal: str, verification: dict) -> None:
    candidate = document["candidate"]
    if (prior["proposal"] != proposal or prior["suite"] != document["suite"]
            or prior["run"] != document["run"] or prior["snapshot"] != document["snapshot"] or prior["workflow"] != candidate["id"]):
        raise ValueError("Verification retry conflicts with the settled proposal")
    if prior["verdict"] == "promote":
        label = _WINNER_LABEL.get(prior.get("winner_arm", ""), "")
        selected = document.get(label)
        replay = prior.get("replay_selection") or {}
        patch = document.get("simplified_patch" if prior.get("winner_arm") == "simplified" else "patch")
        if (not selected or prior["selected_digest"] != selected["digest"] or prior["version"] != selected["version"]
                or replay.get("winner_arm") != prior["winner_arm"] or replay.get("comparative_verdict") != prior["comparative_verdict"]
                or replay.get("archive_sha256") != prior["ablation"]["sha256"] or replay.get("sha256") != document[label + "_sha256"]
                or replay.get("tree_sha256") != document[label + "_tree_sha256"]
                or prior.get("patch") != canonical_sha256(patch)
                or ("frozen_incumbent" in prior) != ("frozen_incumbent" in document)
                or prior.get("frozen_incumbent") != document.get("frozen_incumbent")):
            raise ValueError("Verification retry conflicts with the promoted winner")
    if prior.get("verification") != verification:
        raise ValueError("Verification retry conflicts with the settled suite or expected incumbent")


def _read_reserved_proposal(owner, proposal, project) -> dict:
    document = json.loads((owner / (proposal + ".json")).read_bytes())
    if (document.pop("proposal") != proposal or document["project"] != project
            or hashlib.sha256(canonical_json_bytes(document)).hexdigest() != proposal):
        raise ValueError("Proposal differs from the original reserved response")
    return document


def _recover_verification(state, owner, document, proposal, verification) -> dict | None:
    run = document["run"]
    prior = next((r for r in _observer_rows(owner) if r["run"] == run), None)
    if prior:
        _check_verify_retry(prior, document, proposal, verification)
    recovered = _finish_append(state, owner)
    if recovered and recovered["run"] == run:
        return recovered
    if prior:
        _confirm_replay_selection(owner, prior)
        _confirm_installed(state, owner, prior)
        return prior
    return None


def _verification_inputs(state, suite, row, document, read):
    project, run, snapshot = document["project"], document["run"], document["snapshot"]
    selected = row["selected_digest"]
    expected_best = row["verification"]["expected_best"]
    submitted_suite = row["verification"]["suite"]
    if snapshot != selected or (expected_best is not None and expected_best != selected):
        raise ValueError("Stale expected incumbent")
    if submitted_suite != document["suite"]:
        raise ValueError("Registered workflow suite or benchmark bytes changed")
    _, spec = evaluation.workflow_suite(suite, submitted_suite)
    if document["oracle_sha256"] != template_forge_eval.workload_oracle_sha256():
        raise ValueError("Workflow oracle changed after observation")
    telemetry, checked = retrospectives.observer_source(state, project, run, snapshot, spec, read)
    if evaluation.workflow_arm_pin(checked)["tree_sha256"] != document["baseline_tree_sha256"]:
        raise ValueError("Original workflow tree changed after observation")
    if canonical_sha256(telemetry) != document["telemetry"] or telemetry["leaf_projections"] != document["leaf_projections"]:
        raise ValueError("Original run telemetry changed after observation")
    return spec, telemetry, checked


def verify(state: State, project: str, proposal: str, suite: Path, expected_best: str | None = None,  # noqa: PLR0913, RUF100 - public call signature
           *, read, replay, workspace_runner: evaluation.WorkspaceRunner | None = None) -> dict:
    if not re.fullmatch("[a-f0-9]{64}", proposal):
        raise ValueError("Invalid observer proposal digest")
    owner = _owner(state, project)
    with file_lock(owner / ".lock"):
        document = _read_reserved_proposal(owner, proposal, project)
        run, snapshot = document["run"], document["snapshot"]
        try:
            submitted_suite = evaluation.workflow_suite_digest(suite)
        except (OSError, ValueError) as error:
            raise ValueError(f"Cannot identify verification suite: {error}") from error
        verification = {"suite": submitted_suite, "expected_best": expected_best}
        prior = _recover_verification(state, owner, document, proposal, verification)
        if prior is not None:
            return prior
        workflow = document["candidate"]["id"]
        row = _receipt(run, snapshot, document["suite"], workflow, snapshot)
        if "frozen_incumbent" in document:
            row["frozen_incumbent"] = snapshot
        selected = _best(state, owner, row)
        row.update(selected_digest=selected, proposal=proposal, verification=verification, project=project,
                   patch=hashlib.sha256(canonical_json_bytes(document["patch"])).hexdigest())
        scratch = owner / (proposal + "-replay")
        budget = ObserverBudget(time.monotonic() + document["seconds"], document["tokens"])
        try:
            spec, telemetry, checked = _verification_inputs(state, suite, row, document, read)
            if scratch.exists():
                raise ValueError("Original replay reservation ended without a committed selection")
            source = Path(telemetry["manifest"])
            # A challenger can add a host check. Recompile all reserved arms before spending the one-shot replay.
            with tempfile.TemporaryDirectory(dir=owner) as temp:
                arms = _prepare_arms(state, source, Path(temp), document, spec)
                runner = evaluation.select_replay_runner({"baseline": checked, **arms}, spec, scratch, replay, workspace_runner)
                paths = {label: Path(arm["path"]) for label, arm in arms.items()}
                scratch.mkdir(mode=0o700)
                fsync_directory(owner)
                frozen_suite = scratch / "suite.json"
                frozen_suite.write_bytes(read_raw(suite, 1_048_576))
                evaluation.workflow_suite(frozen_suite, document["suite"])
                limits = {"max_prompt_bytes": telemetry["max_prompt_bytes"], "max_concurrency": telemetry["max_concurrency"],
                          "max_leaf_tokens": spec["max_leaf_tokens"], "endpoint": spec.get("replay_endpoint")}
                sealed = measure_template_trial(state, source, paths["candidate"], frozen_suite, scratch / "trial", runner,
                                                budget, limits, tool_attempts=telemetry["attempts"], suite_sha256=row["suite"],
                                                source=_source_pin(document, proposal), simplified=paths.get("simplified"))
            archive = Path(sealed["path"])
            report = evaluation.ablation_report(frozen_suite, archive, sealed["sha256"])
            _record_trial(row, document, archive, report)
            if report["eligible"]:
                _confirm_source(state, document, read, suite)
                budget.remaining(require_tokens=False)
                label = _WINNER_LABEL[report["winner_arm"]]
                ref = document[label]
                row.update(verdict="promote", selected_digest=ref["digest"], version=ref["version"],
                           patch=canonical_sha256(document["simplified_patch" if label == "simplified" else "patch"]),
                           replay_selection=_selection_receipt(owner, archive, label, report))
        except (retrospectives.SourcePolicyUnavailable, evaluation.RunnerUnavailable):
            raise
        except (ValueError, OSError, KeyError, TypeError, RuntimeError) as error:
            row.update(reason=str(error))
        return _record(state, owner, row, budget)
