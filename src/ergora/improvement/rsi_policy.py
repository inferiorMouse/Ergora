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
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ergora.definitions import bundles, workflows
from ergora.improvement import evaluation, retrospectives
from ergora.storage.assets import (
    canonical_json_bytes,
    check_input_path,
    fsync_directory,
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

    def remaining(self) -> float:
        seconds = self.deadline - time.monotonic()
        if seconds <= 0 or self.tokens <= 0:
            raise ValueError("Retrospective wall or cost cap exhausted")
        return min(seconds, self.wall_cap) if self.wall_cap is not None else seconds

    def reserve(self, tokens: int):
        self.remaining()
        if not 0 < tokens <= self.tokens:
            raise ValueError("Retrospective cost cap cannot fund the frozen replay leaf allowance")
        self.tokens -= tokens
        return ObserverBudget(self.deadline, tokens, self.wall_cap)

    def invoke(self, send, request: dict) -> dict:
        # The trusted data-only transport owns metering and enforces the total request cap.
        reply = send({**request, "max_total_tokens": self.tokens, "timeout_seconds": self.remaining()})
        if "model_revision" in request:
            if not isinstance(reply, dict) or reply.get("model_revision") != request["model_revision"]:
                raise ValueError("Metered reply differs from the pinned model revision")
            reply = {k: v for k, v in reply.items() if k != "model_revision"}
        if not isinstance(reply, dict) or set(reply) != {"response", "tokens"} or type(reply["tokens"]) is not int:
            raise ValueError("Incomplete data-only service cost receipt")
        if not 0 < reply["tokens"] <= self.tokens or not isinstance(reply["response"], dict):
            raise ValueError("Invalid data-only service response or token cost")
        self.tokens -= reply["tokens"]
        if time.monotonic() >= self.deadline:
            raise ValueError("Retrospective wall or cost cap exhausted")
        return reply["response"]


def _restore_native_count(item: dict, failed: bool) -> int:
    usage = item.get("usage") or {}
    usage.pop("tool_output_bytes", None)
    usage.pop("repeated_read_bytes", None)
    normalized = usage.get("normalized_tokens") or {}
    count = normalized.pop("normalized_total", None)
    native = usage.get("total_tokens")
    if failed and "tokens" in usage and "source_sha256" in usage:
        item["usage"] = None
    if type(native) is not int or type(count) is not int:
        return 0
    if failed and item.get("tokens") == count:
        item["tokens"] = native
    return count - native


def _matches_telemetry(telemetry: dict, digest: str) -> bool:
    """Reproduce older projection digests only from reverified attempt evidence."""
    encoded = canonical_json_bytes(telemetry)
    if hashlib.sha256(encoded).hexdigest() == digest:
        return True
    prior = json.loads(encoded)
    prior.setdefault("failed_attempts", {})
    adjustment = sum(_restore_native_count(item, group == "failed_attempts")
                     for group in ("attempts", "failed_attempts") for item in prior.get(group, {}).values())
    key = "agent_tokens" if "agent_tokens" in prior else "tokens"
    if type(prior.get(key)) is int:
        prior[key] -= adjustment
    if hashlib.sha256(canonical_json_bytes(prior)).hexdigest() == digest:
        return True
    prior.pop("failed_attempts")
    for item in prior.get("attempts", {}).values():
        (item.get("usage") or {}).pop("normalized_tokens", None)
    return hashlib.sha256(canonical_json_bytes(prior)).hexdigest() == digest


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
    if row["verdict"] == "promote" and "frozen_incumbent" not in row:
        # Selection is committed by the ledger. Finish the immutable import first, including on recovery.
        ref = row["selected_digest"]
        library = workflows.library(state.root)
        existing = library.lookup(row["workflow"], row["version"])
        if existing is not None and existing["digest"] != ref:
            row.update(verdict="no-change", reason="Immutable workflow version already has different content",
                       selected_digest=row["snapshot"])
            del row["version"]
        else:
            staged = workflows.library(owner / (row["proposal"] + "-replay") / "assets")
            bundle = staged.get(row["workflow"], row["version"])
            library.import_bundle(Path(bundle["path"]), expected_digest=ref)
    _confirm_replay_selection(owner, row)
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
            with file_lock(state.root / ".workflow-definitions.lock", timeout=budget.remaining()):
                selected = _best(state, owner, row)
                if selected != row["snapshot"]:
                    row["selected_digest"] = selected
                    raise ValueError("Incumbent changed before publication")
                budget.remaining()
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


def _confirm_replay_selection(owner: Path, row: dict) -> None:
    if row["verdict"] != "promote" or "frozen_incumbent" not in row:
        return
    if not re.fullmatch("[a-f0-9]{64}", row["proposal"]):
        raise ValueError("Invalid archived replay proposal")
    # The selected topology and its benchmark grant belong to the original run.
    path = owner / (row["proposal"] + "-replay") / "candidate-manifest"
    checked = workflows.inspect_manifest(check_input_path(path, owner))
    root = checked["manifest"]["root"]
    if (row.get("replay_selection") != {"path": path.relative_to(owner).as_posix(), "sha256": checked["digest"]}
            or root["id"] != row["workflow"] or root["version"] != row["version"] or root["digest"] != row["selected_digest"]):
        raise ValueError("Selected replay manifest differs from its archived benchmark revision")


def _best(state: State, owner: Path, selection: dict) -> str:
    workflow = selection["workflow"]
    for row in reversed(_observer_rows(owner)):
        if row["workflow"] == workflow and row["verdict"] == "promote":
            if "frozen_incumbent" in row:
                _confirm_replay_selection(owner, row)
                return row["selected_digest"]
            published = workflows.library(state.root).get(workflow, row["version"])
            if published["digest"] != row["selected_digest"]:
                raise ValueError("Previously selected workflow version differs from its receipt")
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


def _observer_patch(response, run, snapshot, budget) -> dict:
    if (set(response) != {"run", "snapshot", "patch"} or response["run"] != run or response["snapshot"] != snapshot):
        raise ValueError("Observer response differs from its run, snapshot or patch contract")
    budget.remaining()
    patch = response["patch"]
    if patch is None:
        raise ValueError("Observer proposed no change")
    if not isinstance(patch, dict):
        raise ValueError("Observer must return at most one patch")
    return patch


def _check_observer_admission(row, telemetry, checked, spec, rows) -> None:
    if row["selected_digest"] != row["snapshot"]:
        raise ValueError("Stale selected workflow head")
    evaluation.replay_graph(checked, spec)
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
            files = retrospectives.read_baseline_files(source, checked["inventory"])
            request = {"operation": "observe", "run": run, "snapshot": snapshot, "telemetry": {
                       k: v for k, v in telemetry.items() if k != "manifest"}, "files": files, "history": rows,
                       "editable_text": spec["editable_text"], "optional_nodes": spec["optional_nodes"],
                       "response_contract": {"run": run, "snapshot": snapshot, "patch":
                           "null, {path,before,after}, or {operation:add|remove,optional_node}"}}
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
            patch = _observer_patch(response, run, snapshot, budget)
            row["patch"] = hashlib.sha256(canonical_json_bytes(patch)).hexdigest()
            with tempfile.TemporaryDirectory(dir=attempt) as temp:
                candidate = retrospectives.observer_candidate(state, source, Path(temp) / "assets", patch, spec)
            document = {"project": project, "run": run, "snapshot": snapshot, "suite": suite_digest, "patch": patch,
                        "telemetry": hashlib.sha256(canonical_json_bytes(telemetry)).hexdigest(),
                        "candidate": candidate["manifest"]["root"], "tokens": budget.tokens}
            if "frozen_incumbent" in row:
                document["frozen_incumbent"] = snapshot
            evaluation.workflow_suite(suite, suite_digest)
            if hashlib.sha256(canonical_json_bytes(read(state, project, run, snapshot))).hexdigest() != document["telemetry"]:
                raise ValueError("Original run telemetry changed during observation")
            document["seconds"] = budget.remaining()
            sha = hashlib.sha256(canonical_json_bytes(document)).hexdigest()
            result = {"proposal": sha, **document}
            write_immutable_record(proposal_file, result)
        except (ValueError, OSError, KeyError, TypeError, RuntimeError) as error:
            return _record(state, owner, {**row, "reason": str(error)})
        write_immutable_record(owner / (sha + ".json"), result)
        return result


def _timing_repeats(results: dict, spec: dict) -> set[str]:
    candidate = results["candidate"]
    repeats = set()
    if candidate["reason"] or not all(score == 1 for score in candidate["scores"]):
        return repeats
    for label, arm in results.items():
        if not arm["reason"] and evaluation.timing_only(candidate["metrics"], arm["metrics"], spec):
            repeats.update(("candidate", label))
    return repeats


def _freeze_trial_inputs(directory, baseline, candidate, budget) -> dict:
    check_input_path(directory.absolute(), directory.absolute().parent)
    if any(directory.resolve().is_relative_to(path.resolve()) for path in (baseline, candidate)):
        raise ValueError("Trial capture requires a new directory outside both input manifests")
    directory.mkdir(mode=0o700)
    manifests = {}
    for label, path in (("baseline", baseline), ("candidate", candidate)):
        budget.remaining()
        original = workflows.inspect_manifest(path)
        frozen = directory / label / "manifest"
        shutil.copytree(path, frozen, symlinks=True)
        manifests[label] = workflows.inspect_manifest(frozen)
        if manifests[label]["digest"] != original["digest"]:
            raise ValueError("Workflow changed during trial capture")
    return manifests


def _measure_trial_arms(manifests, arms, spec, measure) -> None:
    # Freeze every deletion before spending tokens. A broken bypass gives no retention witness.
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
                           suite_sha256: str | None = None, source: dict | None = None) -> dict:
    """Freeze every arm before replaying any case under the original shared allowance."""
    suite_sha, spec = evaluation.workflow_suite(suite, suite_sha256)
    if "pairs" not in spec:
        raise ValueError("Template measurement needs a paired suite")
    limits = {**limits, "model_revision": spec["model_revision"],
              "max_prompt_bytes": min(limits["max_prompt_bytes"], spec.get("max_prompt_bytes", 16_384))}
    if limits["max_leaf_tokens"] != spec["max_leaf_tokens"] or limits["endpoint"] != spec["replay_endpoint"]:
        raise ValueError("Measurement requires the suite's frozen replay limits and endpoint")
    manifests = _freeze_trial_inputs(directory, baseline, candidate, budget)
    candidate = Path(manifests["candidate"]["path"])
    original = manifests["baseline"]["manifest"]
    if (original["root"]["id"] != spec["workflow"] or original["grant"] != manifests["candidate"]["manifest"]["grant"]
            or (source is not None and (source["snapshot"] != original["root"]["digest"]
                                        or source["manifest_sha256"] != manifests["baseline"]["digest"]))):
        raise ValueError("Template trial requires matching workflow identity, snapshot and grants")
    units = retrospectives.ablation_units(candidate, spec, baseline=Path(manifests["baseline"]["path"]))
    arms = {label: {"manifest_sha256": checked["digest"], "root": checked["manifest"]["root"]}
            for label, checked in manifests.items()}
    for i, unit in enumerate(units):
        label = f"deletion-{i}"
        try:
            budget.remaining()
            with tempfile.TemporaryDirectory(dir=directory) as temp:
                deletion = retrospectives.observer_candidate(state, candidate, Path(temp) / "assets", unit["patch"], spec)
                frozen = directory / label / "manifest"
                shutil.copytree(deletion["path"], frozen, symlinks=True)
            manifests[label] = {**deletion, "path": str(frozen)}
            arms[label] = {"manifest_sha256": deletion["digest"], "root": deletion["manifest"]["root"]}
        except (ValueError, OSError, KeyError, TypeError) as error:
            arms[label] = {"error": str(error)}

    def measure(label, sample):
        evaluation.workflow_suite(suite, suite_sha)
        result = evaluation.workflow_replay(Path(manifests[label]["path"]), spec, directory / label / sample,
                                            replay, budget, limits, tool_attempts=tool_attempts)
        arms[label][sample + "_sha256"] = result["ref"]
        return result

    _measure_trial_arms(manifests, arms, spec, measure)
    path = directory / "ablation.json"
    index = {"format": "workflow-ablation", "suite_sha256": suite_sha, "evaluator_sha256": spec["evaluator_sha256"],
             "source": source, "model_revision": spec["model_revision"], "limits": limits, "arms": arms,
             "units": [unit["selector"] for unit in units]}
    write_immutable_record(path, index)
    raw = read_raw(path, 1_048_576)
    if bundles.parse_json(raw.decode(), "Sealed ablation index") != index:
        raise ValueError("Ablation index changed during capture")
    return {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()}


@dataclass
class _ProposalReplay:
    state: State
    suite: Path
    scratch: Path
    replay: Any
    budget: ObserverBudget
    source: Path

    def measure(self, row, spec, candidate, limits, telemetry):
        attempts = telemetry["attempts"]
        snapshot = row["snapshot"]
        if "pairs" in spec:
            sealed = measure_template_trial(self.state, self.source, Path(candidate["path"]), self.suite, self.scratch / "trial",
                                            self.replay, self.budget, limits, tool_attempts=attempts, suite_sha256=row["suite"],
                                            source={"project": row["project"], "run": row["run"], "proposal": row["proposal"],
                                                    "snapshot": snapshot, "manifest_sha256": telemetry["manifest_digest"]})
            archive = Path(sealed["path"])
            row["ablation"] = {**sealed, "path": archive.relative_to(self.scratch.parent).as_posix()}
            report = evaluation.ablation_report(self.suite, archive, sealed["sha256"])
            self._record_trial_receipts(row, candidate, report, archive)
            return report["eligible"], report["reason"], report["deltas"]
        results = []
        for label, manifest in (("baseline", self.source), ("candidate", Path(candidate["path"]))):
            evaluation.workflow_suite(self.suite, row["suite"])
            result = evaluation.workflow_replay(manifest, spec, self.scratch / label, self.replay, self.budget, limits, tool_attempts=attempts)
            results.append(result)
            row[label + "_replay"] = {"sha256": result["ref"], "path": str(Path(result["path"]).relative_to(self.scratch.parent))}
            if not result["complete"]:
                raise ValueError(result["reason"] or "Incomplete replay")
        evaluation.workflow_suite(self.suite, row["suite"])
        baseline, revised = results
        promote, reason, deltas = evaluation.workflow_verdict(baseline["metrics"], revised["metrics"], spec)
        if baseline["reason"] or revised["reason"]:
            return False, baseline["reason"] or revised["reason"], deltas
        if any(new < old - spec["score_tolerance"] for old, new in zip(baseline["scores"], revised["scores"], strict=True)):
            return False, "End-to-end case quality regressed", deltas
        if promote:
            evaluation.confirm_workflow_replay(baseline, spec, snapshot)
            evaluation.confirm_workflow_replay(revised, spec, candidate["manifest"]["root"]["digest"])
        return promote, reason, deltas

    def _record_trial_receipts(self, row, candidate, report, archive) -> None:
        snapshot = row["snapshot"]
        for label, digest in (("baseline", snapshot), ("candidate", candidate["manifest"]["root"]["digest"])):
            arm = report["receipts"][label]
            if arm["root"]["digest"] != digest or (label == "candidate" and arm["manifest_sha256"] != candidate["digest"]):
                raise ValueError("Trial arm differs from the reserved proposal")
            if "replay_sha256" in arm:
                path = archive.parent / label / "replay" / "result.json"
                row[label + "_replay"] = {"sha256": arm["replay_sha256"], "path": path.relative_to(self.scratch.parent).as_posix()}
        row["paired"] = {label: {k: arm[k] for k in ("recall", "false_alarm_rate")}
                         for label in ("baseline", "candidate") if "metrics" in (arm := report["arms"][label])}

    def confirm_selection(self, row, candidate, document, read) -> None:
        self.budget.remaining()
        ref = document["candidate"]
        if workflows.inspect_manifest(Path(candidate["path"]))["digest"] != candidate["digest"]:
            raise ValueError("Replayed candidate manifest changed before publication")
        telemetry = read(self.state, document["project"], document["run"], document["snapshot"])
        if not _matches_telemetry(telemetry, document["telemetry"]):
            raise ValueError("Source telemetry changed during replay")
        evaluation.workflow_suite(self.suite, document["suite"])
        self.budget.remaining()
        row.update(verdict="promote", selected_digest=ref["digest"], version=ref["version"])
        if "frozen_incumbent" in row:
            row["replay_selection"] = {"path": Path(candidate["path"]).relative_to(self.scratch.parent).as_posix(),
                                       "sha256": candidate["digest"]}


def _check_verify_retry(prior: dict, document: dict, proposal: str, verification: dict) -> None:
    candidate = document["candidate"]
    if (prior["proposal"] != proposal or prior["suite"] != document["suite"]
            or prior["snapshot"] != document["snapshot"] or prior["workflow"] != candidate["id"]):
        raise ValueError("Verification retry conflicts with the settled proposal")
    if prior["verdict"] == "promote" and (prior["selected_digest"], prior["version"]) != (candidate["digest"], candidate["version"]):
        raise ValueError("Verification retry conflicts with the promoted candidate")
    recorded = prior.get("verification")
    if recorded is None and prior["baseline_replay"]:
        # Earlier replay required both the pinned suite and an explicit incumbent digest.
        recorded = {"suite": prior["suite"], "expected_best": prior["snapshot"]}
    if verification != recorded:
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
    telemetry, _ = retrospectives.observer_source(state, project, run, snapshot, spec, read)
    if not _matches_telemetry(telemetry, document["telemetry"]):
        raise ValueError("Original run telemetry changed after observation")
    return spec, telemetry


def verify(state: State, project: str, proposal: str, suite: Path, expected_best: str | None = None, *, read, replay) -> dict:  # noqa: PLR0913, RUF100 - public call signature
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
        row.update(selected_digest=selected, proposal=proposal, verification=verification,
                   patch=hashlib.sha256(canonical_json_bytes(document["patch"])).hexdigest())
        scratch = owner / (proposal + "-replay")
        budget = ObserverBudget(time.monotonic() + document["seconds"], document["tokens"])
        try:
            spec, telemetry = _verification_inputs(state, suite, row, document, read)
            if scratch.exists():
                raise ValueError("Original replay reservation ended without a committed selection")
            scratch.mkdir()
            fsync_directory(owner)
            source = Path(telemetry["manifest"])
            candidate = retrospectives.observer_candidate(state, source, scratch / "assets", document["patch"], spec)
            if candidate["manifest"]["root"] != document["candidate"]:
                raise ValueError("Candidate differs from the original atomic patch")
            limits = {"max_prompt_bytes": telemetry["max_prompt_bytes"], "max_concurrency": telemetry["max_concurrency"],
                      "max_leaf_tokens": spec["max_leaf_tokens"], "endpoint": spec["replay_endpoint"]}
            if "pairs" in spec:
                row["project"] = project
            session = _ProposalReplay(state, suite, scratch, replay, budget, source)
            promote, reason, deltas = session.measure(row, spec, candidate, limits, telemetry)
            row.update(reason=reason, deltas=deltas)
            if promote:
                session.confirm_selection(row, candidate, document, read)
        except (ValueError, OSError, KeyError, TypeError, RuntimeError) as error:
            row.update(reason=str(error))
        return _record(state, owner, row, budget)
