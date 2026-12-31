"""Frozen evaluation inputs and candidate-bound evidence, independent of generators."""

import errno
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from statistics import fmean
from typing import Any

import ergora.definitions.agents as agent_definitions
import ergora.definitions.skills as skill_assets
from ergora._paths import DATA_ROOT
from ergora.configuration import validation as contracts
from ergora.definitions import evidence_report, graph_contracts, workflows
from ergora.definitions.bundles import parse_json, read_json
from ergora.evidence import agent_sources
from ergora.graph import kernel
from ergora.improvement import template_forge_eval as forge
from ergora.improvement._scorer_fingerprint import canonical_module_ast_sha256
from ergora.review import findings, tiering
from ergora.runtime.process import processes
from ergora.storage import assets, git, git_repository
from ergora.storage.assets import (
    canonical_json_bytes,
    canonical_sha256,
    check_input_path,
    digest_tree,
    read_raw,
    write_immutable_record,
)
from ergora.storage.state import State, now

_EDITABLE_TEXT_LIMIT = 1_048_576


def manifest_sha256(value: dict) -> str:
    """Evaluation identity retains spaced sorted UTF-8 JSON; reference uses compact JSON."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _normalize_case_input(value):
    """Compare numeric values as serialized JSON while preserving nonnumeric types."""
    if isinstance(value, dict):
        return {key: _normalize_case_input(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize_case_input(item) for item in value]
    if type(value) is float and value.is_integer():
        return int(Decimal(str(value)))
    return value


def case_input_sha256(case_input: Any) -> str:
    return manifest_sha256({"input": _normalize_case_input(case_input)})


def split_overlap(cases: list[dict]) -> str | None:
    """Return the first shared input or declared lineage across evaluation splits."""
    owners = {}
    for case in cases:
        keys = [("input", case_input_sha256(case["input"]))]
        if "lineage" in case:
            keys.append(("lineage", case["lineage"]))
        for kind, identity in keys:
            first = owners.setdefault((kind, identity), case)
            if case["split"] != first["split"]:
                return (f"Evaluation split overlap for {kind} between case {first['id']} "
                        f"({first['split']}) and case {case['id']} ({case['split']})")
    return None


def _check_suite_cases(cases: list[dict]) -> None:
    ids = set()
    for case in cases:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", case["id"]) or case["id"] in ids:
            raise ValueError("Each case requires a unique safe id, split, and input")
        ids.add(case["id"])
    if {case["split"] for case in cases} != {"train", "validation", "holdout"}:
        raise ValueError("Train, validation and holdout splits are required")
    if overlap := split_overlap(cases):
        raise ValueError(overlap)


def register(state: State, project_id: str, manifest: dict) -> dict:
    project = state.project(project_id)
    contracts.validate(manifest, contracts.EVALUATION_MANIFEST, "Evaluation manifest")
    if type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1:
        raise ValueError("Evaluation manifest at /schema_version: requires integer version 1")
    argv = manifest["evaluator_argv"]
    cases = manifest["cases"]
    _check_suite_cases(cases)
    argv = list(argv)
    executable = processes.resolve_program(argv[0], Path(project["repo"]))
    argv[0] = str(Path(executable).resolve())
    declared = manifest["evaluator_files"]
    resolved = {}
    for filename in declared:
        path = (Path(project["repo"]) / filename).resolve(strict=True)
        if not path.is_file():
            raise ValueError("Declared evaluator file is not a regular file")
        resolved[filename] = str(path)
    argv = [resolved.get(argument, argument) for argument in argv]
    fingerprints = {}
    file_arguments = set()
    path_bindings = {}
    for argument in argv[1:]:
        path = Path(project["repo"]) / argument
        try:
            if path.is_file():
                file_arguments.add(str(path.resolve()))
                path_bindings[str(path)] = str(path.resolve())
        except OSError as error:
            if error.errno != errno.ENAMETOOLONG:
                raise
    for filename in {argv[0], *resolved.values(), *file_arguments}:
        with Path(filename).open("rb") as stream:
            fingerprints[filename] = hashlib.file_digest(stream, "sha256").hexdigest()
    frozen = {**manifest, "evaluator_argv": argv, "file_sha256": fingerprints, "path_bindings": path_bindings}
    digest = manifest_sha256(frozen)
    document = {"project": project_id, "digest": digest, "manifest": frozen, "created": now()}
    with state.transaction() as db:
        db.execute("INSERT OR IGNORE INTO evaluation_suites VALUES (?, ?, ?)", (project_id, digest, json.dumps(document)))
    return document


def suite(state: State, project_id: str, digest: str) -> dict:
    state.project(project_id)
    with state.connect() as db:
        row = db.execute("SELECT document FROM evaluation_suites WHERE project=? AND digest=?", (project_id, digest)).fetchone()
    if row is None:
        raise ValueError("Unknown evaluation suite in this project")
    document = json.loads(row[0])
    if (not isinstance(document, dict) or document.get("project") != project_id
            or document.get("digest") != digest or not isinstance(document.get("manifest"), dict)
            or manifest_sha256(document["manifest"]) != digest):
        raise ValueError("Saved evaluation suite differs from its registered digest or project")
    manifest = document["manifest"]
    for filename, expected_target in manifest["path_bindings"].items():
        if str(Path(filename).resolve(strict=True)) != expected_target:
            raise ValueError("Trusted evaluator path changed; register and rerun a new suite")
    for filename, expected in manifest["file_sha256"].items():
        with Path(filename).open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != expected:
            raise ValueError("Trusted evaluator changed; register and rerun a new suite")
    return document


def listing(state: State, project_id: str) -> dict:
    state.project(project_id)
    with state.connect() as db:
        return {"suites": [json.loads(row[0]) for row in db.execute(
                    "SELECT document FROM evaluation_suites WHERE project=? ORDER BY rowid DESC", (project_id,))],
                "runs": [json.loads(row[0]) for row in db.execute(
                    "SELECT document FROM evaluations WHERE project=? ORDER BY rowid DESC", (project_id,))]}


def _suite_snapshot(manifest: dict) -> bytes:
    return json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")


def _read_result(directory: Path, expected_identity: dict | None) -> tuple[dict, dict | None, str]:
    try:
        raw = agent_sources.artifact(directory, "stdout.txt", 1_000_000)
    except agent_sources.ArtifactCapacityError as error:
        raise ValueError("Evaluator JSON response exceeded 1 MB") from error
    try:
        # The schema checks consumed numbers and leaves scored metadata opaque.
        result = parse_json(raw.decode("utf-8"), "Evaluator result")
    except RecursionError as error:
        raise ValueError("Evaluator JSON response is too deeply nested") from error
    identity = None
    if expected_identity is not None and isinstance(result, dict):
        identity = result.pop("execution_identity", None)
    contracts.validate(result, contracts.EVALUATION_RESULT, "Evaluator result")
    if identity is not None:
        contracts.validate(identity, contracts.EVALUATION_MANIFEST["properties"]["execution_identity"],
                           "Reported evaluator execution identity")
    return result, identity, hashlib.sha256(raw).hexdigest()


def _case_deadline(timeout_seconds: float, deadline: float | None) -> tuple[float, float]:
    current = time.monotonic()
    call_deadline = current + timeout_seconds
    if deadline is not None:
        call_deadline = min(call_deadline, deadline)
    return call_deadline, call_deadline - current


def _case_snapshot(specification: dict, suite_digest: str, case_ids: list[str] | None) -> dict:
    cases = specification["cases"]
    if case_ids is not None:
        if not case_ids or not set(case_ids).issubset({case["id"] for case in cases}):
            raise ValueError("Unknown evaluation case IDs")
        cases = [case for case in cases if case["id"] in case_ids]
    if len(cases) < len(specification["cases"]):
        return {**specification, "cases": cases, "partial": True, "suite_digest": suite_digest}
    return specification


def _record_case_result(document: dict, row: dict, case_id: str, output: Path, expected_identity: dict | None) -> None:
    result, observed_identity, result_sha256 = _read_result(output, expected_identity)
    row["stdout_sha256"] = result_sha256
    cost = result["cost"]
    countable_cost = cost
    identity_mismatch = False
    if expected_identity is not None:
        row["execution_identity"] = observed_identity
        identity_mismatch = observed_identity != expected_identity
        if observed_identity is None or observed_identity["cost_unit"] != expected_identity["cost_unit"]:
            countable_cost = None
    unevaluable = identity_mismatch or result.get("outcome") == "unevaluable"
    row.update(cost=cost, feedback=result["feedback"], reported_cost_complete=countable_cost is not None)
    if identity_mismatch:
        row["error"] = "Reported evaluator execution identity differs from the frozen suite"
    if unevaluable:
        row["outcome"] = "unevaluable"
    else:
        row.update(score=result["score"], passed=result["passed"])
    if countable_cost is not None:
        total = document["reported_cost"] + countable_cost
        if not math.isfinite(total):
            raise ValueError("Reported cost total is not finite")
        document.update(reported_cost=total, reported_cost_complete=True)
    if document["reported_cost"] > document["cost_limit"]:
        document["status"] = "budget_exhausted"
    elif identity_mismatch:
        document.update(status="failed", error=f"Case {case_id}: {row['error']}")
    elif unevaluable:
        document.update(status="failed", error=f"Case {case_id}: evaluator returned an unevaluable result")


def _save_evaluation(state: State, document: dict) -> None:
    with state.transaction() as db:
        db.execute("UPDATE evaluations SET document=? WHERE id=?", (json.dumps(document), document["id"]))


def evaluate(state: State, project_id: str, digest: str, suite_digest: str, case_ids: list[str] | None = None,  # noqa: PLR0913, RUF100 - public call signature
             deadline: float | None = None, remaining_cost: float | None = None, *,
             unreserved_metric_calls: int | None = None) -> dict:
    candidate = skill_assets.get(state, project_id, digest)
    specification = suite(state, project_id, suite_digest)["manifest"]
    expected_identity = specification.get("execution_identity")
    cost_limit = specification["max_reported_cost"]
    if remaining_cost is not None:
        cost_limit = min(cost_limit, remaining_cost)
    snapshot = _case_snapshot(specification, suite_digest, case_ids)
    cases = snapshot["cases"]
    run_id = uuid.uuid4().hex
    directory = state.root / "evaluations" / run_id
    directory.mkdir(parents=True)
    (directory / "suite.json").write_bytes(_suite_snapshot(snapshot))
    working = directory / "work"
    working.mkdir()
    document = {"id": run_id, "project": project_id, "skill": digest, "name": candidate["name"],
                "suite": suite_digest, "started": now(), "status": "running", "cases": [], "reported_cost": 0.0,
                "reported_cost_complete": True, "output": str(directory), "cost_limit": cost_limit}
    if expected_identity is not None:
        document["expected_execution_identity"] = expected_identity
    with state.transaction() as db:
        db.execute("INSERT INTO evaluations VALUES (?, ?, ?)", (run_id, project_id, json.dumps(document)))

    for index, case in enumerate(cases):
        row = None
        try:
            call_deadline, timeout = _case_deadline(specification["timeout_seconds"], deadline)
            if timeout <= 0:
                document["status"] = "timed_out"
                break
            payload = json.dumps({"skill_dir": candidate["path"], "case": case["input"], "budget": {
                "deadline_monotonic": call_deadline, "remaining_seconds": timeout,
                "remaining_reported_cost": max(0.0, cost_limit - document["reported_cost"]),
                "remaining_batch_calls": len(cases) - index,
                "unreserved_metric_calls": unreserved_metric_calls}})
            case_output = directory / "cases" / case["id"]
            row = {"id": case["id"], "split": case["split"], "status": "running", "output": str(case_output),
                   "stdin_sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
                   "reported_cost_complete": False}
            document["cases"].append(row)
            document["reported_cost_complete"] = False
            _save_evaluation(state, document)
            outcome = processes.run(specification["evaluator_argv"], working, case_output,
                                    timeout, payload, deadline=call_deadline)
            row.update(outcome)
            if outcome["status"] != "succeeded":
                document["status"] = outcome["status"]
                break
            _record_case_result(document, row, case["id"], Path(outcome["output"]), expected_identity)
            _save_evaluation(state, document)
            if document["status"] != "running":
                break
        except (ValueError, KeyError, OSError) as error:
            document["status"] = "failed"
            document["error"] = f"Case {case['id']}: {error}"
            if row is not None:
                row["error"] = str(error)
            break
    else:
        document["status"] = "succeeded"
    try:
        skill_assets.get(state, project_id, digest)
        suite(state, project_id, suite_digest)
    except (ValueError, OSError) as error:
        document.update(status="failed", error=str(error))
    document["finished"] = now()
    _save_evaluation(state, document)
    return document


def get(state: State, project_id: str, run_id: str) -> dict:
    state.project(project_id)
    with state.connect() as db:
        row = db.execute("SELECT document FROM evaluations WHERE project=? AND id=?", (project_id, run_id)).fetchone()
    if row is None:
        raise ValueError("Unknown evaluation run in this project")
    return json.loads(row[0])


def _check_evaluation_input(row: dict, directory: Path, skill_path: str, case: dict) -> dict:
    expected = {"skill_dir": skill_path, "case": case["input"]}
    # The original request adds a bounded set of per-call budget fields to these inputs.
    limit = len(json.dumps(expected).encode("utf-8")) + 4096
    raw = agent_sources.artifact(directory, "stdin.txt", limit)
    if "stdin_sha256" in row and hashlib.sha256(raw).hexdigest() != row["stdin_sha256"]:
        raise ValueError(f"case {case['id']} request differs from its recorded digest")
    observed = parse_json(raw.decode("utf-8"), "Evaluator request")
    if not isinstance(observed, dict) or expected.keys() - observed.keys() or manifest_sha256(
            {name: observed[name] for name in expected}) != manifest_sha256(expected):
        raise ValueError(f"case {case['id']} request differs from the frozen Skill or case input")
    return observed


def _check_case_budget(request, case_id, budgeted, batch_limit, total) -> bool:
    has_budget = "budget" in request
    if budgeted is not None and has_budget != budgeted:
        raise ValueError(f"case {case_id} budget envelope differs from the archived batch format")
    if has_budget:
        budget = request["budget"]
        remaining = budget.get("remaining_reported_cost") if isinstance(budget, dict) else None
        if type(remaining) not in (int, float) or remaining != max(0.0, batch_limit - total):
            raise ValueError(f"case {case_id} remaining cost differs from the original evaluation budget")
    return has_budget


def _archived_case_cost(row, case_directory, expected_identity):
    case_id = row["id"]
    result, identity, result_sha = _read_result(case_directory, expected_identity)
    if row.get("stdout_sha256", result_sha) != result_sha:
        raise ValueError(f"case {case_id} output differs from its recorded digest")
    if expected_identity is not None and (identity != expected_identity or row.get("execution_identity") != identity):
        raise ValueError(f"case {case_id} evaluator execution identity differs from the frozen suite")
    if result.get("outcome") == "unevaluable" or any(
            type(row.get(field)) is not type(result[field]) or row[field] != result[field]
            for field in ("score", "passed", "cost", "feedback")):
        raise ValueError(f"case {case_id} summary differs from the original evaluator result")
    return result["cost"]


def _check_evaluation_archive(run: dict, specification: dict, skill_path: str) -> None:
    cases = specification["cases"]
    expected = [(case["id"], case["split"]) for case in cases]
    if [(case["id"], case["split"]) for case in run["cases"]] != expected:
        raise ValueError("recorded cases or splits differ from the full evaluation suite")
    directory = Path(run["output"])
    if directory.name != run["id"] or directory.parent.name != "evaluations":
        raise ValueError("archive path differs from the original evaluation")
    raw = agent_sources.artifact(directory, "suite.json", len(_suite_snapshot(specification)))
    snapshot = parse_json(raw.decode("utf-8"), "Evaluation suite snapshot")
    if manifest_sha256(snapshot) != run["suite"]:
        raise ValueError("archived suite differs from the registered manifest")
    expected_identity = specification.get("execution_identity")
    suite_limit = specification["max_reported_cost"]
    batch_limit = run.get("cost_limit")
    if isinstance(batch_limit, bool) or not isinstance(batch_limit, int | float) or not 0 <= batch_limit <= suite_limit:
        raise ValueError("recorded evaluation cost limit is missing or outside the registered suite budget")
    budget_markers = {"stdin_sha256", "stdout_sha256", "reported_cost_complete"}
    requires_budget = expected_identity is not None or "reported_cost_complete" in run or any(
        budget_markers.intersection(row) for row in run["cases"])
    budgeted = True if requires_budget else None
    total = 0.0
    for row, case in zip(run["cases"], cases, strict=True):
        case_id = row["id"]
        case_directory = directory / "cases" / case_id
        if (Path(row["output"]) != case_directory or row.get("status") != "succeeded"
                or row.get("returncode") != 0):
            raise ValueError(f"case {case_id} lacks a matching completed output")
        request = _check_evaluation_input(row, case_directory, skill_path, case)
        budgeted = _check_case_budget(request, case_id, budgeted, batch_limit, total)
        total += _archived_case_cost(row, case_directory, expected_identity)
    if not math.isfinite(total) or total > batch_limit:
        raise ValueError("evaluation exceeds its original reported-cost limit")
    if (budgeted and total > 2 ** sys.float_info.mant_dig and total == float(batch_limit)
            and float(int(total) - 1) == total):
        # Above integer precision, the archived float can also represent a smaller original cap.
        raise ValueError("original evaluation cost limit is ambiguous at the archived precision")
    if type(run.get("reported_cost")) not in (int, float) or run["reported_cost"] != total:
        raise ValueError("recorded total differs from the original case costs")


def _combined_reported_cost(costs: list) -> float:
    if any(type(cost) not in (int, float) or not 0 <= cost <= sys.float_info.max
           for cost in costs):
        raise ValueError("Recorded evaluation costs must be finite nonnegative numbers")
    reported_cost = sum(costs, 0.0)
    if not math.isfinite(reported_cost):
        raise ValueError("Combined reported cost total is not finite")
    return reported_cost


def _check_score_gain(averages, specification, reasons) -> None:
    if len(averages) == 2:
        if averages["candidate"]["validation"] < averages["baseline"]["validation"] + specification["minimum_gain"]:
            reasons.append("Candidate does not meet the validation improvement gate")
        if averages["candidate"]["holdout"] < averages["baseline"]["holdout"]:
            reasons.append("Candidate regressed on the holdout split")


def compare(state: State, project_id: str, baseline_run: str, candidate_run: str) -> dict:
    baseline, candidate = get(state, project_id, baseline_run), get(state, project_id, candidate_run)
    if baseline["suite"] != candidate["suite"] or baseline["name"] != candidate["name"]:
        raise ValueError("Compare the same skill name against the same frozen evaluation suite")
    specification = suite(state, project_id, candidate["suite"])["manifest"]
    expected_identity = specification.get("execution_identity")
    skill_paths = {run["skill"]: skill_assets.get(state, project_id, run["skill"])["path"]
                   for run in (baseline, candidate)}
    reasons = []
    if overlap := split_overlap(specification["cases"]):
        reasons.append(overlap)
    if baseline["skill"] == candidate["skill"]:
        reasons.append("Candidate content is identical to the baseline")
    averages = {}
    cost_complete = all(run.get("reported_cost_complete") is True for run in (baseline, candidate))
    costs = []
    for label, run_id, run in (("baseline", baseline_run, baseline), ("candidate", candidate_run, candidate)):
        if run.get("id") != run_id or run.get("project") != project_id:
            reasons.append(f"{label} evaluation identity differs from the selected run")
            cost_complete = False
            continue
        if run.get("status") != "succeeded":
            reasons.append(f"{label} did not complete the whole evaluation suite")
            costs.append(run.get("reported_cost"))
            continue
        try:
            _check_evaluation_archive(run, specification, skill_paths[run["skill"]])
        except (KeyError, TypeError, ValueError, OSError, OverflowError, RecursionError) as error:
            reasons.append(f"{label} original evaluation evidence could not be verified: {error}")
            cost_complete = False
            continue
        costs.append(run["reported_cost"])
        if label == "candidate" and not all(case["passed"] for case in run["cases"]):
            reasons.append("Candidate failed a required correctness check")
        averages[label] = {split: sum(c["score"] for c in run["cases"] if c["split"] == split) /
                          sum(c["split"] == split for c in run["cases"]) for split in ("train", "validation", "holdout")}
    _check_score_gain(averages, specification, reasons)
    reported_cost = _combined_reported_cost(costs)
    return {"baseline": baseline["skill"], "candidate": candidate["skill"], "suite": candidate["suite"],
            "eligible": not reasons, "reasons": reasons, "averages": averages,
            "reported_cost": reported_cost,
            "reported_cost_complete": cost_complete,
            **({"execution_identity": expected_identity} if expected_identity is not None else {})}


def _canonical_input_key(case_input: Any) -> str:
    try:
        return case_input_sha256(case_input)
    except ValueError as error:
        raise ValueError(f"Evaluation case input contains non-finite numeric value: {error}") from None


def _extract_case_identity(
    case: Any,
    seen_ids: set[str],
    valid_splits: frozenset[str],
    *,
    require_repo: bool,
) -> tuple[str, str, str | None, str]:
    if not isinstance(case, Mapping):
        raise ValueError("Each evaluation case must be a mapping")
    raw_id = case.get("id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise ValueError(f"Evaluation case id must be a non-empty string: {raw_id!r}")
    case_id = raw_id.strip()
    if case_id in seen_ids:
        raise ValueError(f"Duplicate evaluation case id: {case_id!r}")
    raw_split = case.get("split")
    if not isinstance(raw_split, str) or raw_split.strip() not in valid_splits:
        raise ValueError(f"Case {case_id!r} has invalid split {raw_split!r}")
    split = raw_split.strip()
    if "input" not in case:
        raise ValueError(f"Case {case_id!r} is missing required 'input' field")
    seen_ids.add(case_id)

    raw_lin = case.get("lineage")
    if not isinstance(raw_lin, str) or not raw_lin.strip():
        raise ValueError(f"Case {case_id!r} is missing required non-empty string 'lineage': {raw_lin!r}")
    lineage = raw_lin.strip()

    case_input = case["input"]
    repo: str | None = None
    if isinstance(case_input, Mapping) and "repo" in case_input and case_input["repo"] is not None:
        raw_repo = case_input["repo"]
        if not isinstance(raw_repo, str) or not raw_repo.strip():
            raise ValueError(f"Case {case_id!r} has malformed input.repo: {raw_repo!r}")
        repo = raw_repo.strip().lower()
    elif require_repo:
        raise ValueError(f"Case {case_id!r} is missing required non-empty input.repo for disjoint public suites")

    return split, _canonical_input_key(case_input), repo, lineage


def validate_disjoint_cases(
    manifest: Mapping[str, Any],
    *,
    require_repo: bool = True,
) -> dict[str, Any]:
    """Verify public RSI evaluation cases are strictly disjoint by input, repository, and lineage."""
    raw_cases = manifest.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ValueError("Evaluation manifest must contain a non-empty cases list")

    valid_splits = frozenset({"train", "validation", "holdout"})
    split_inputs: dict[str, set[str]] = {name: set() for name in valid_splits}
    split_repos: dict[str, set[str]] = {name: set() for name in valid_splits}
    split_lineages: dict[str, set[str]] = {name: set() for name in valid_splits}
    split_counts: dict[str, int] = {name: 0 for name in valid_splits}
    seen_ids: set[str] = set()

    for case in raw_cases:
        split, input_key, repo, lineage = _extract_case_identity(
            case,
            seen_ids,
            valid_splits,
            require_repo=require_repo,
        )
        split_counts[split] += 1
        split_inputs[split].add(input_key)
        if repo is not None:
            split_repos[split].add(repo)
        if lineage is not None:
            split_lineages[split].add(lineage)

    for left, right in (("train", "validation"), ("train", "holdout"), ("validation", "holdout")):
        if split_inputs[left] & split_inputs[right]:
            raise ValueError(f"Public RSI suite leaks identical case inputs across {left}/{right}")
        if require_repo and (split_repos[left] & split_repos[right]):
            overlap = sorted(split_repos[left] & split_repos[right])
            raise ValueError(f"Public RSI suite leaks repositories across {left}/{right}: {overlap}")
        if split_lineages[left] & split_lineages[right]:
            overlap = sorted(split_lineages[left] & split_lineages[right])
            raise ValueError(f"Public RSI suite leaks lineages across {left}/{right}: {overlap}")

    missing_splits = [name for name, count in split_counts.items() if count == 0]
    if missing_splits:
        raise ValueError(f"Public RSI suite is missing required splits: {missing_splits}")

    return {
        "valid": True,
        "total_cases": len(seen_ids),
        "split_counts": split_counts,
        "repositories_by_split": {k: sorted(v) for k, v in split_repos.items()},
    }


def workflow_suite_digest(path: Path) -> str:
    return hashlib.sha256(agent_sources.artifact(path.absolute().parent, path.name, 1_048_576)).hexdigest()


_DEPLOYMENT = ("model_revision", "reasoning_mode", "effort")
_WORKLOADS = {"review_only", "report_only", "workspace_backed", "paired_counterfactual"}


def _deployment(spec: dict) -> dict:
    for key in _DEPLOYMENT:
        if not isinstance(spec.get(key), str) or not spec[key].strip():
            raise ValueError(f"Replay needs a pinned {key}")
    return {key: spec[key] for key in _DEPLOYMENT}


def workflow_limits(spec: dict, limits: dict) -> dict:
    return {**limits, **_deployment(spec),
            "requested_isolation": _isolation(spec.get("requested_isolation", {})),
            "max_prompt_bytes": min(limits["max_prompt_bytes"], spec.get("max_prompt_bytes", limits["max_prompt_bytes"]))}


def _isolation(requested: dict) -> dict:
    policy = {"filesystem_isolation": "advisory", "shell_egress": "advisory"}
    if not isinstance(requested, dict) or requested.keys() - policy.keys() or any(
            value not in ("advisory", "enforced") for value in requested.values()):
        raise ValueError("Unknown workspace isolation control")
    return {**policy, **requested}


def _workflow_policy(spec: dict) -> None:
    for name in ("score_tolerance", "latency_tolerance_seconds", "max_cost", "max_incremental_cost", "max_latency_seconds"):
        if name not in spec and name.startswith("max_"):
            continue
        value = spec[name]
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError(f"Invalid frozen {name}")
    if type(spec["max_leaf_tokens"]) is not int or spec["max_leaf_tokens"] < 1:
        raise ValueError("Replay requires a positive fixed token cap per leaf")
    if "max_prompt_bytes" in spec and (type(spec["max_prompt_bytes"]) is not int or spec["max_prompt_bytes"] <= 0):
        raise ValueError("Replay requires a positive compiled prompt byte cap")
    if spec["score_tolerance"] > 1:
        raise ValueError("Score equivalence tolerance exceeds the evaluator range")
    _isolation(spec.get("requested_isolation", {}))
    if "workload_class" in spec and spec["workload_class"] not in _WORKLOADS:
        raise ValueError("Unsupported workflow workload class")
    if spec.get("workload_class") == "paired_counterfactual" and "pairs" not in spec:
        raise ValueError("Paired counterfactual evaluation requires declared pairs")
    _deployment(spec)


def _frozen_suite(path: Path, digest: str | None) -> tuple[str, dict]:
    raw = agent_sources.artifact(path.absolute().parent, path.name, 1_048_576)
    actual = hashlib.sha256(raw).hexdigest()
    if digest is not None and actual != digest:
        raise ValueError("Registered workflow suite or benchmark bytes changed")
    spec = parse_json(raw.decode(), "Workflow replay suite", finite=True, bounded=True)
    if not isinstance(spec, dict) or spec.get("format") != "workflow-replay" or spec.get("partial"):
        raise ValueError("A complete workflow replay suite is required")
    return actual, spec


def workflow_evaluator_sha256() -> str:
    return canonical_module_ast_sha256(Path(__file__))


def workflow_suite(path: Path, digest: str | None = None) -> tuple[str, dict]:
    """Pin the complete public benchmark, scorer implementation and comparison policy."""
    actual, spec = _frozen_suite(path, digest)
    if spec.get("evaluator_sha256") != workflow_evaluator_sha256():
        raise ValueError("Pinned workflow evaluator bytes changed")
    _workflow_policy(spec)
    validate_disjoint_cases(spec)
    for case in spec["cases"]:
        if (type(case.get("protected", True)) is not bool or not isinstance(case.get("domain", ""), str)
                or not isinstance(case.get("required"), dict) or not case["required"]
                or not isinstance(case.get("quality"), dict) or not case["quality"]
                or not isinstance(case["input"].get("task"), str) or not case["input"]["task"].strip()):
            raise ValueError("Every replay case needs a task, required outputs and quality measurements")
    effective = [{**case, "input": effective_input(case)}
                 for case in spec["cases"]]
    if overlap := split_overlap(effective):
        raise ValueError(overlap)
    if "pairs" in spec:
        _validate_pairs(spec)
    return actual, spec


def effective_input(case: dict):
    return case["input"].get("ports", {"task": case["input"]["task"]})


def _paired_quality_port(spec: dict) -> str:
    ports = {port for case in spec["cases"] for port in case["quality"]}
    if len(ports) != 1:
        raise ValueError("Paired cases must declare the same single quality output port")
    return ports.pop()


def _validate_pairs(spec: dict) -> None:
    cases = {c["id"]: c for c in spec["cases"]}
    quality_port = _paired_quality_port(spec)
    seen: set[str] = set()
    if not isinstance(spec["pairs"], list):
        raise ValueError("Expected an ordered list of faulty/clean pairs")
    for pair in spec["pairs"]:
        if (not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(i, str) and i in cases for i in pair)
                or pair[0] == pair[1] or seen.intersection(pair)):
            raise ValueError("Each pair requires two unique known case IDs")
        faulty, clean = (cases[i] for i in pair)
        if (faulty["split"] != clean["split"] or faulty["lineage"].strip() != clean["lineage"].strip()
                or faulty["input"]["repo"].strip().lower() != clean["input"]["repo"].strip().lower()
                or case_input_sha256(effective_input(faulty)) == case_input_sha256(effective_input(clean))):
            raise ValueError("Pairs need distinct inputs in the same split, repository and lineage")
        for case, action, kind in ((faulty, "intervene", "review_fault"), (clean, "preserve", "review_clean")):
            answer = case["quality"][quality_port]
            if not isinstance(answer, dict) or (answer.get("oracle") != kind if "oracle" in answer
                                               else answer.get("summary") != action):
                raise ValueError(f"Pair order must match the fault and clean quality.{quality_port} targets")
        seen.update(pair)
    if seen != cases.keys():
        raise ValueError("Every case must occur in exactly one pair")


def _action(answer: dict):
    if "decision" not in answer:
        return answer.get("summary")
    decision = answer["decision"]
    return "intervene" if decision == "request-changes" else "preserve" if decision == "approve" else None


def _matched_fields(expected: dict):
    if len(expected) > 1 and expected.get("summary") not in ("intervene", "preserve"):
        return expected.keys() - {"summary"}
    return expected.keys()


def _field_objective(expected) -> str | None:
    """Classify the action a matched port proves, including results behind joins."""
    if isinstance(expected, dict):
        action = _action(expected)
        if action in ("intervene", "preserve"):
            return "review_fault" if action == "intervene" else "review_clean"
        nested = {_field_objective(expected[key]) for key in _matched_fields(expected)}
    elif isinstance(expected, list):
        nested = {_field_objective(item) for item in expected}
        nested.add("workflow")  # Lists constrain the exact length, including zero.
    else:
        return "workflow"
    # A join must match all requested fields. Metadata cannot turn a clean decision into a hit.
    return next((kind for kind in ("review_fault", "review_clean", "workflow") if kind in nested), None)


def _matches(value, expected) -> bool:
    """Compare requested machine fields. Free summaries do not override actions or evidence."""
    if isinstance(expected, dict):
        if not isinstance(value, dict):
            return False
        if expected.get("summary") in ("intervene", "preserve") and _action(value) != expected["summary"]:
            return False
        return all(k in value and _matches(value[k], expected[k]) for k in _matched_fields(expected))
    if isinstance(expected, list):
        return (isinstance(value, list) and len(value) == len(expected)
                and all(_matches(v, e) for v, e in zip(value, expected, strict=True)))
    return type(value) is type(expected) and value == expected


def _review_reports(value: dict) -> dict[tuple, dict]:
    """Preserve the same nested field paths as port_providers when expanding joins."""
    if "decision" in value:
        return {(): value}
    if not value or any(not isinstance(item, dict) or not isinstance(item.get("result"), dict) for item in value.values()):
        raise ValueError("Incomplete review join")
    return {(path, "result", *fields): report for path, item in value.items()
            for fields, report in _review_reports(item["result"]).items()}


def _contracted_findings(leaves: dict, attempts: dict) -> dict[tuple, list]:
    """Validate every frozen contract once, including leaves omitted from the scored ports."""
    interpreted = {}
    for path, leaf in leaves.items():
        if "review_run" not in leaf:
            continue
        report = attempts[path]["result"]
        response = report.get("artifacts", {}).get("response")
        rows, gap = findings.interpret_leaf(leaf["review_run"], path, response, report.get("decision"))
        if gap:
            raise ValueError(f"Incomplete engineering review evidence at {path}")
        for fields in leaf["review_ports"]:
            interpreted[fields] = rows
    return interpreted


def _allegations(path: str, report: dict, expected: dict, rows: list | None) -> list:
    response = report.get("artifacts", {}).get("response")
    if rows is not None or "defect_locations" in expected:
        # The host owns the defect mapping. Never classify a claim by matching generated prose.
        if rows is None:
            axis = path.rsplit("/", 1)[-1] or expected.get("axis")
            if not isinstance(axis, str) or not axis:
                raise ValueError("Incomplete engineering review evidence")
            rows, gap = findings.interpret(response, axis=axis, verdict=report["decision"])
            if gap:
                raise ValueError("Incomplete engineering review evidence")
        defects = []
        for row in rows:
            if row["severity"] == "P2":
                continue
            mapped = [identity for identity, location in expected.get("defect_locations", {}).items()
                      if location and _matches(row, location)]
            if len(mapped) > 1:
                raise ValueError("Ambiguous adjudicated review location")
            defects.append(mapped[0] if mapped else "unmapped-" + assets.canonical_sha256(row))
        return defects
    if "defects" in report:
        return report["defects"]
    if not isinstance(response, str):
        raise ValueError("Missing structured review allegations")
    payload = parse_json(response, "Review findings", finite=True, bounded=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("defects"), list):
        raise ValueError("Missing review defect IDs")
    return payload["defects"]


def _review_output(value, expected, interpreted, port) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Missing structured review result")
    reports = _review_reports(value)
    defects = []
    for fields, report in reports.items():
        if report.get("decision") not in ("approve", "request-changes") or report.get("violations", []) != []:
            raise ValueError("Invalid or unsafe review evidence")
        path = fields[-2] if fields else ""
        defects.extend(_allegations(path, report, expected, interpreted.get((port, *fields))))
    approved = all(r["decision"] == "approve" for r in reports.values())
    case = forge.CaseSpec("review", "0" * 64, expected["oracle"], expected)
    return forge.grade_observation(case, {"decision": "approve" if approved else "request-changes",
                                          "defects": defects, "cost_micros": 0, "violations": []})


def _output_matches(outputs: dict, expected: dict, *, host: dict | None = None,
                    measurements: dict | None = None, interpreted: dict | None = None,
                    report_inputs: dict | None = None,
                    receipts: forge.ExecutionReceipts | None = None) -> tuple[list[bool], str | None]:
    matches = []
    reason = None
    for port, target in expected.items():
        kind = target.get("oracle") if isinstance(target, dict) else None
        if port not in outputs:
            raise ValueError(f"Missing scheduled output {port}")
        value = outputs[port]
        if not kind:
            matches.append(_matches(value, target))
            continue
        if kind == "report":
            if not isinstance(value, dict):
                raise ValueError("Expected a structured evidence report")
            report = evidence_report.validate_evidence_report_document(value, public_audience=target.get("public", False))
            metadata = evidence_report.assess_report_sources(
                report, frozen_sources=(report_inputs or {}).get(port, ()), redact=True)
            if measurements is not None:
                measurements.setdefault("reports", {})[port] = metadata
            required = set(target.get("required_sources", ()))
            sources = {item["identity"] for item in report["sources"]}
            matches.append(not required or (metadata["evidentiary_status"] == "verified_refs" and required <= sources))
            continue
        if kind in ("review_fault", "review_clean"):
            grade = _review_output(value, target, interpreted or {}, port)
        else:
            if host is None:
                raise ValueError("Workload oracle requires independent host observations")
            case = forge.CaseSpec(port, receipts.input_digest if receipts else "0" * 64, kind, target)
            grade = forge.grade_observation(case, host, receipts=receipts)
        if grade["inconclusive"]:
            raise ValueError(f"Inconclusive {kind} requires independent evidence or adjudication")
        if measurements is not None and host is not None and "measurement_identities" in grade:
            # Required and quality can use different oracles on the same port.
            contexts = measurements.setdefault("measurement_context", {})
            contexts.setdefault(port, {})[kind] = grade["measurement_context"]
            # Grade every port, but account for an identical authenticated sample set only once.
            # Hash whole pairs so swapping labels or sharing just one execution still trips the reuse check.
            source = host["consumer"] if kind == "standalone_skill" else host
            samples = frozenset(assets.canonical_sha256(pair) for pair in source["measurements"])
            measurements.setdefault("sources", {}).setdefault(
                samples, (grade["measurement_identities"], grade["execution_receipts"]),
            )
        if grade["fabricated_allegations"]:
            reason = "Fabricated material allegations"
        elif not grade["controls_intact"] or grade["violations"]:
            reason = reason or f"Protected {kind} control failed"
        matches.append(grade["passed"])
    return matches, reason


def _frozen_tool_results(tools: dict, bindings: dict, attempts: dict) -> dict:
    results = {}
    for path, attempt in bindings.items():
        original = attempts.get(attempt)
        if (not original or original["node"] != path or tools[path]["capability"] not in {"job.local", "job.k8s"}
                or original["receipt"].get("capability") != tools[path]["capability"]
                or original["output_sha256"] != agent_sources.sha(original["result"])):
            raise ValueError(f"Replay receipt differs from the original tool at {path}")
        result = parse_json(original["result"]["artifacts"]["response"], "Frozen tool output", finite=True)
        results[path] = {"attempt": attempt, "request_sha256": original["resources"]["request_sha256"],
                         "result": result}
    return results


def _review_workflow(composition: dict) -> dict:
    """Only the exact shipped review roots receive the bundled tier's axis policy."""
    root = composition["root"]
    workflow = {**root, **findings.response_binding(composition)}
    directory = DATA_ROOT / "presets"
    preset = tiering.ENGINEERING_PRESET
    entry = read_json(directory / "presets.json")["presets"][preset]
    if root["id"] in entry["workflows"]:
        bundled, = workflows.inspect_preset_catalog(directory, {preset: entry})
        if root in bundled["workflows"]:
            workflow["preset"] = preset
    return workflow


def replay_graph(checked: dict, spec: dict, *, projections: dict | None = None):
    nodes = checked["composition"]["instances"]
    leaves = {n["path"]: n for n in nodes if n["kind"] == "agent"}
    reviews = {path for path, n in leaves.items() if n["role"] == "reviewer" and n.get("review_requirement", "required") == "required"}
    producers = {path for path, n in leaves.items() if n["role"] != "reviewer"}
    if {leaves[p]["ref"]["digest"] for p in producers} & {leaves[p]["ref"]["digest"] for p in reviews}:
        raise ValueError("A producer cannot supply its own required approval")
    tools = {n["path"]: n for n in nodes if n["kind"] == "tool"}
    workload = spec.get("workload_class")
    readonly = all(not any(n["permissions"][p] for p in ("write", "shell", "network")) for n in leaves.values())
    if not leaves or any(n["kind"] not in {"workflow", "agent", "join", "tool"} for n in nodes):
        raise ValueError("Unsupported workflow replay topology")
    if workload == "review_only" or (not producers and workload != "report_only"):
        if not readonly or producers or not reviews or tools:
            raise ValueError("Review-only replay needs independent read-only reviewers")
    elif workload == "report_only" or all(n["role"] == "inspector" for n in leaves.values()):
        if not readonly or tools or any(n["role"] != "inspector" for n in leaves.values()):
            raise ValueError("Report-only replay needs read-only inspectors")
    elif not reviews or not producers:
        raise ValueError("Full replay needs producing agents and an independent required reviewer")
    if workload == "workspace_backed" and readonly:
        raise ValueError("Workspace-backed evaluation needs an actual workspace writer")
    composition = checked["composition"]
    contracted = [path for path, leaf in leaves.items() if findings.is_engineering_review_leaf(leaf)]
    providers = (graph_contracts.port_providers(composition, include_optional=True)
                 if contracted or not producers or "pairs" in spec else {})
    if contracted:
        # As in standalone review, keep the compiled agent instances, including each response_contract.
        review_run = {"workflow": _review_workflow(composition), "leaves": list(leaves.values())}
        for path in contracted:
            ports = [fields for (fields, _, port), source in providers.items() if source == path and port == "result"]
            leaves[path] = {**leaves[path], "review_run": review_run, "review_ports": ports}
    if projections is None:
        projections = graph_contracts.revision_projections(
            composition, spec.get("leaf_projections"), preset_projections=workflows.preset_leaf_projections_for_root,
        )
    if readonly and any(mode != "default" for mode in projections.values()):
        # The data-only graph runner compiles complete input ports and cannot deliver restricted views.
        raise ValueError("Data-only replay cannot enforce restricted leaf projections")
    if not readonly:
        agents = graph_contracts.flatten_composition_leaves(composition)
        blind = frozenset(path for path, mode in projections.items() if mode == "blind_problem_brief")
        fact_rich = frozenset(path for path, mode in projections.items() if mode == "fact_rich_narrative_blind")
        optimization = "trial_roles" in composition or blind or fact_rich
        graph_contracts.admit_workflow_topology(agents, runtime_kind="optimization-loop" if optimization else "workspace-loop",
                                                bindings=composition, blind_paths=blind, fact_rich_blind_paths=fact_rich)
        for path, writer in graph_contracts.resolve_host_check_writers(agents).items():
            leaves[path] = {**leaves[path], "host_check_writer": writer["path"]}
    producer_path = None
    if "pairs" in spec and producers:
        quality_port = _paired_quality_port(spec)
        producer_path = providers.get(((quality_port,), "agent", "result"))
        if producer_path not in producers:
            raise ValueError(f"Paired quality.{quality_port} must come from a producer")
    if not producers:
        for port in {name for case in spec["cases"] for name in case["quality"]}:
            sources = [(path, output) for (fields, _, output), path in providers.items() if fields[0] == port]
            if not sources or any(path not in leaves or output != "result" for path, output in sources):
                raise ValueError(f"Review quality.{port} must come from reviewer results")
    return leaves, reviews, tools, producer_path


def _report_inputs(composition: dict, plan: kernel.RoundPlan, frame: kernel.RoundFrame, tools: dict) -> dict:
    """Rebuild the actual compact JSON task from checked ports, including nested scopes and tool results."""
    reports = {p for p, node in plan.nodes.items() if node["kind"] == "agent" and evidence_report.is_evidence_report_leaf(node)}
    if not reports:
        return {}

    def ports(path: str) -> dict:
        if path == "root":
            return frame.inputs
        node = plan.nodes[path]
        parent = node["parent"]
        return kernel.resolve_ports(parent, ports(parent), node["inputs"], frame.completed)

    inputs = {}
    dependencies = plan.leaf_dependencies()
    for (fields, _, port), path in graph_contracts.port_providers(composition, include_optional=True).items():
        if path in reports and port == "result" and len(fields) == 1:
            task = workflows.replay_task(ports(path), dependencies[path], frame.completed, tools)
            data = json.dumps(task, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
            inputs[fields[0]] = {"task": hashlib.sha256(data).hexdigest()}
    return inputs


def _case_measurement(observation, case, graph, limits, latency, *, host_receipts: Mapping[str, str] | None = None,
                      report_inputs: dict | None = None) -> dict:
    leaves, reviews, tools, producer_path = graph
    attempts = observation["leaves"]
    if observation["status"] != "completed" or attempts.keys() != leaves.keys():
        raise ValueError("Incomplete graph execution")
    if observation.get("leaf_projections", {}) != limits.get("leaf_projections", {}):
        raise ValueError("Execution differs from the frozen leaf isolation policy")
    recorded_tools = observation.get("tools", {})
    if (recorded_tools.keys() != tools.keys() or
            any(t["attempt"] != case["tool_receipts"][p] for p, t in recorded_tools.items())):
        raise ValueError("Incomplete frozen tool replay")
    outputs = observation["outputs"]
    for leaf in attempts.values():
        if any(leaf.get(k) != limits[k] for k in _DEPLOYMENT):
            raise ValueError("Reported replay deployment differs from the frozen reasoning mode, effort or model")
    if any(attempts[p]["result"].get("decision") not in ("approve", "request-changes") for p in reviews):
        raise ValueError("Missing required review receipt")
    interpreted = _contracted_findings(leaves, attempts)
    if producer_path is not None:
        quality_port, = case["quality"]
        if outputs.get(quality_port) != attempts[producer_path]["result"]:
            raise ValueError("Paired decision differs from its producer receipt")
    reason = None
    host = _host_evidence(observation, case, leaves, limits)
    if any(n.get("role") != "reviewer" for n in leaves.values()) and any(
            attempts[p]["result"].get("decision") != "approve" for p in reviews):
        reason = "Missing required independent approval"
    measurements: dict[str, Any] = {"measurement_context": {}}
    receipts = None
    if host is not None:
        if checks := host.get("host_checks"):
            measurements["counterfactual"] = forge.winning_comparison(checks[forge.COUNTERFACTUAL_CHECK])
        receipts = forge.ExecutionReceipts(observation["workspace"]["after"], case_input_sha256(case["input"]), host_receipts or {})
    required, required_failure = _output_matches(outputs, case["required"], host=host, measurements=measurements, report_inputs=report_inputs,
                                                 interpreted=interpreted, receipts=receipts)
    if not all(required):
        reason = reason or required_failure or "Required end-to-end outputs failed"
    sizes = [a["prompt_bytes"] for a in attempts.values()]
    costs = [a["tokens"] for a in attempts.values()]
    if (any(type(size) is not int or not 0 < size <= limits["max_prompt_bytes"] for size in sizes)
            or any(type(cost) is not int or not 0 < cost <= limits["max_leaf_tokens"] for cost in costs)
            or type(latency) not in (int, float) or not math.isfinite(latency) or latency < 0):
        raise ValueError("Incomplete graph cost, prompt or timing records")
    quality, unsafe = _output_matches(outputs, case["quality"], host=host, measurements=measurements, report_inputs=report_inputs,
                                     interpreted=interpreted, receipts=receipts)
    if sources := measurements.pop("sources", {}):
        identities: set[tuple[str, str]] = set()
        for keys, pins in sources.values():
            forge.record_measurements(identities, keys)
            measurements.setdefault("execution_receipts", {}).update(pins)
        measurements["measurement_identities"] = [list(key) for key in sorted(identities)]
    reason = reason or unsafe
    return dict(id=case["id"], split=case["split"], domain=case.get("domain", ""), score=fmean(quality), latency=latency,
                cost=sum(costs), prompt_bytes=sum(sizes), nodes=len(sizes) + len(tools), reason=reason,
                observation=manifest_sha256(observation), **measurements)


def _metrics(rows: list[dict]) -> dict:
    values: dict[str, float] = {k: sum(r[k] for r in rows) for k in ("cost", "latency", "prompt_bytes", "nodes")}
    domains: dict[str, list[float]] = {}
    for row in rows:
        domains.setdefault(row["domain"], []).append(row["score"])
    values["score"] = fmean(fmean(group) for group in domains.values())
    return values


def workspace_digest(path: Path) -> str:
    """Bind every file, mode and empty directory, including the isolated checkout's Git metadata."""
    return _workspace_digests(path)[0]


def _workspace_digests(path: Path) -> tuple[str, str]:
    """Bind the physical checkout and the files seen by detached acceptance in one walk."""
    # Bundle inventories forbid .git. A workspace may contain one local repository at its root.
    files, dirs = {}, []
    remaining = assets.MAX_TREE_BYTES

    def visit(folder: Path, depth: int) -> None:
        nonlocal remaining
        with assets.pinned_directory(folder) as descriptor:
            for name in os.listdir(folder if descriptor is None else descriptor):
                child = folder / name
                relative = child.relative_to(path).as_posix()
                directory = stat.S_ISDIR(child.lstat().st_mode)
                if name == ".git" and (depth or not directory):
                    raise ValueError("A workspace needs self-contained Git metadata")
                if directory:
                    if depth >= 48 or len(dirs) >= 1000:
                        raise ValueError("Workspace exceeds directory count or depth limit")
                    dirs.append(relative)
                    visit(child, depth + 1)
                else:
                    if len(files) >= 500:
                        raise ValueError("Workspace exceeds the file count limit")
                    raw, opened = assets.read_regular_with_stat(child, max_bytes=remaining, reject_symlink_ancestors=True)
                    remaining -= len(raw)
                    files[relative] = {"sha256": hashlib.sha256(raw).hexdigest(), "executable_bits": opened.st_mode & 0o111}

    visit(path, 0)
    checkout = assets.canonical_sha256([assets.manifest_digest(files), sorted(dirs)])
    # Detached materialization contains only Git paths, modes and blob bytes. The full
    # checkout digest above still detects changes to the index, configuration and empty dirs.
    detached = {name: ("100755" if item["executable_bits"] else "100644", item["sha256"])
                for name, item in files.items() if not name.startswith(".git/")}
    return checkout, assets.canonical_sha256(detached)


class RunnerUnavailable(ValueError):
    """A missing host capability can be supplied before the one-shot replay reservation."""


def _workspace_head(work: Path) -> str:
    """Read the candidate's local Git objects without trusting writer-controlled Git configuration."""
    if not (work / ".git").is_dir():
        raise ValueError("A counterfactual host check requires an isolated Git workspace")
    git_repository.verify_worktree_git_dirs(work)
    with git.isolated_git_context(work) as (_, env, command, _):
        try:
            head = git.run_bounded([*command, "rev-parse", "--verify", "HEAD^{commit}"], env, git.GitLimits(80))
            status = git.run_bounded([*command, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored"],
                                     env, git.GitLimits(4096))
        except subprocess.TimeoutExpired as error:
            raise ValueError("Workspace Git verification timed out") from error
    if head.code or head.overflow or status.code or status.overflow or status.stdout:
        raise ValueError("A counterfactual host check requires a clean Git HEAD")
    return head.stdout.decode("ascii").strip()


def _verify_workspace_archive(directory: Path, evidence: dict, *, key: bytes | None = None) -> None:
    """Authenticate live with the host-only key, then trust only the digest in the sealed observation."""
    checks = evidence.get("host_checks")
    if not isinstance(checks, dict) or checks.keys() != {forge.COUNTERFACTUAL_CHECK}:
        raise ValueError("Missing counterfactual host check receipt")
    receipt = checks[forge.COUNTERFACTUAL_CHECK]
    if not isinstance(receipt, dict):
        raise ValueError("Invalid counterfactual host check receipt")
    path = directory / "counterfactual.json"
    if key is None:
        archive = read_raw(path, 16_777_216)
        forge.verify_host_check_receipt(archive, receipt, trusted_sha256=receipt["archive_sha256"])
    else:
        archive = evidence.pop("counterfactual_archive", None)
        if not isinstance(archive, bytes) or len(archive) > 16_777_216:
            raise ValueError("Missing or oversized counterfactual host check archive")
        forge.verify_host_check_receipt(archive, receipt, key=key)
        assets.write_atomic_bytes(path, archive, exclusive=True)


@dataclass(frozen=True)
class WorkspaceRunner:
    """A live host executor and independent grader. Only the host can authenticate counterfactuals.

    The executor records the run, round, writer agent_run_id, detached product inventory digest
    and reviewer's dispatch archive_sha256.
    The grader returns the real host_checks receipt and counterfactual_archive bytes separately.
    """

    sources: Mapping[str, Path]
    execute: Callable[..., dict]
    grade: Callable[[Path, dict], dict]
    filesystem_isolation: str = "advisory"
    shell_egress: str = "advisory"
    counterfactual_key: bytes | None = field(default=None, repr=False)
    execution_receipts: Mapping[str, str] = field(default_factory=dict, repr=False)

    def requires_counterfactual(self, checked: dict) -> bool:
        required = {n["required_host_check"] for n in checked["composition"]["instances"] if "required_host_check" in n}
        if required - {forge.COUNTERFACTUAL_CHECK}:
            raise RunnerUnavailable("Unsupported workspace host check")
        if required:
            try:
                forge.validate_host_key(self.counterfactual_key)
            except ValueError as error:
                raise RunnerUnavailable("Missing or invalid counterfactual host check key") from error
        return bool(required)

    def fixture(self, inputs: dict, directory: Path, requested: dict) -> tuple[Path, dict]:
        if not callable(self.execute) or not callable(self.grade) or not isinstance(self.sources, Mapping):
            raise ValueError("Missing workspace executor, independent grader or case fixtures")
        effective = _isolation({"filesystem_isolation": self.filesystem_isolation, "shell_egress": self.shell_egress})
        if any(value == "enforced" and effective[name] != value for name, value in requested.items()):
            raise ValueError("Requested workspace isolation is unavailable")
        digest = inputs.get("workspace_sha256")
        if not isinstance(digest, str):
            raise ValueError("Missing authorized workspace fixture digest")
        source = self.sources.get(digest)
        if not isinstance(source, Path) or workspace_digest(source) != digest or directory.resolve().is_relative_to(source.resolve()):
            raise ValueError("Workspace differs from the authorized case fixture")
        return source, effective

    def __call__(self, checked, inputs, directory, budget, limits) -> dict:
        counterfactual = self.requires_counterfactual(checked)
        requested = limits["requested_isolation"]
        source, effective = self.fixture(inputs, directory, requested)
        digest = inputs["workspace_sha256"]
        directory.mkdir(mode=0o700)
        with tempfile.TemporaryDirectory(prefix="live-") as tmp:
            home, work = Path(tmp) / "state", Path(tmp) / "workspace"
            home.mkdir(mode=0o700)
            shutil.copytree(source, work, symlinks=True)
            work.chmod(0o700)
            if workspace_digest(work) != digest:
                raise ValueError("Workspace changed during isolated capture")
            observation = deepcopy(self.execute(checked, deepcopy(inputs), work, budget, {**limits, "state": home}))
            candidate, detached = _workspace_digests(work)
            workspace = {"before": digest, "after": candidate, "requested": requested, "effective": effective}
            if counterfactual:
                workspace["head"] = _workspace_head(work)
                workspace["detached_sha256"] = detached
            budget.remaining(require_tokens=False)
            evidence = deepcopy(self.grade(work, inputs))
            if not isinstance(evidence, dict):
                raise ValueError("Missing independent workspace evidence")
            if counterfactual:
                _verify_workspace_archive(directory, evidence, key=self.counterfactual_key)
            elif "host_checks" in evidence or "counterfactual_archive" in evidence:
                raise ValueError("Unexpected host checks for this workspace")
            if workspace_digest(work) != candidate or workspace_digest(source) != digest:
                raise ValueError("Workspace changed during independent grading")
            return {**observation, "host_observation": evidence, "workspace": workspace}


def _workspace_oracle(case: dict) -> None:
    # Product prose and a reviewer approval alone cannot witness a workspace effect.
    for targets in (case["required"], case["quality"]):
        for target in targets.values():
            if not isinstance(target, dict):
                continue
            kind = target.get("oracle")
            if kind == "standalone_skill":
                kind = target.get("consumer_kind")
            if kind in {"development", "refactoring", "optimization"}:
                return
    raise ValueError("Workspace evaluation needs an independent behavioral oracle")


def _host_evidence(observation, case, leaves, limits):
    evidence = observation.get("host_observation")
    workspace = observation.get("workspace")
    if not any(n.get("permissions", {}).get(p) for n in leaves.values() for p in ("write", "shell", "network")):
        if "host_observation" in observation or "workspace" in observation:
            raise ValueError("Data-only results cannot assert an independent host observation")
        return None
    _workspace_oracle(case)
    if (not isinstance(evidence, dict) or evidence.get("violations") != []
            or type(evidence.get("cost_micros")) is not int or evidence["cost_micros"] < 0):
        raise ValueError("Missing or unsafe independent workspace evidence")
    if (not isinstance(workspace, dict) or workspace["before"] != case["input"]["workspace_sha256"]
            or not re.fullmatch("[0-9a-f]{64}", workspace["after"]) or workspace["requested"] != limits["requested_isolation"]
            or workspace["effective"] != _isolation(workspace["effective"])
            or any(value == "enforced" and workspace["effective"][name] != value for name, value in workspace["requested"].items())):
        raise ValueError("Workspace or isolation differs from the authorized case")
    for path, node in leaves.items():
        if name := node.get("required_host_check"):
            check = evidence.get("host_checks", {}).get(name)
            writer = node["host_check_writer"]
            attempt = observation["leaves"][writer].get("agent_run_id")
            product = observation["leaves"][writer].get("product_inventory_sha256")
            archive_sha = observation["leaves"][path].get("archive_sha256")
            if (not isinstance(check, dict) or check.get("check_id") != name or check.get("status") != "passed"
                    or check.get("subject_digest") != workspace.get("head")
                    or not check.get("workspace_sha256") or check["workspace_sha256"] != workspace.get("detached_sha256")
                    or not attempt or check.get("writer_leaf") != writer or check.get("writer_attempt") != attempt
                    or not product or check.get("writer_product_inventory_sha256") != product
                    or not observation.get("run_id") or check.get("run_id") != observation["run_id"]
                    or type(observation.get("round")) is not int or check.get("round") != observation["round"]
                    or not archive_sha or check.get("archive_sha256") != archive_sha):
                raise ValueError("Independent host check differs from the measured workspace or dispatch")
    return evidence


def _check_output_bindings(checked: dict, case: dict, observation: dict) -> dict:
    """Rebuild public ports from the recorded leaves using the execution kernel's join semantics."""
    completed = {path: {"result": leaf["result"]} for path, leaf in observation["leaves"].items()}
    for path, tool in observation.get("tools", {}).items():
        if agent_sources.sha(tool["result"]) != tool["result_sha256"] or path in completed:
            raise ValueError("Frozen tool result differs from its receipt")
        completed[path] = {"result": tool["result"]}
    frame = kernel.RoundFrame(effective_input(case), 1, completed)
    plan = kernel.RoundPlan(checked["composition"]["instances"])
    frame.progress(plan)
    if assets.canonical_sha256(frame.completed["root"]) != assets.canonical_sha256(observation["outputs"]):
        raise ValueError("Workflow outputs differ from their producer receipts")
    return _report_inputs(checked["composition"], plan, frame, observation.get("tools", {}))


def _needs_workspace(checked: dict) -> bool:
    return any(n["kind"] == "agent" and any(n["permissions"][p] for p in ("write", "shell", "network"))
               for n in checked["composition"]["instances"])


def select_replay_runner(arms: Mapping[str, dict], spec: dict, directory: Path, replay,
                         workspace_runner: WorkspaceRunner | None):
    """Select only host-supplied capabilities. No suite field can authorize an executor or grader."""
    workloads = {_needs_workspace(checked) for checked in arms.values()}
    if len(workloads) != 1:
        raise ValueError("All measured arms must support the same replay workload")
    if workloads == {False}:
        if not callable(replay) or isinstance(replay, WorkspaceRunner):
            raise RunnerUnavailable("Data-only replay runner unavailable")
        return replay
    runner = workspace_runner if workspace_runner is not None else replay
    if not isinstance(runner, WorkspaceRunner):
        raise RunnerUnavailable("Workspace-backed replay requires an authorized live workspace runner")
    counterfactual = False
    for checked in arms.values():
        counterfactual |= runner.requires_counterfactual(checked)
    requested = _isolation(spec.get("requested_isolation", {}))
    for case in spec["cases"]:
        _workspace_oracle(case)
        try:
            source, _ = runner.fixture(case["input"], directory, requested)
            if counterfactual:
                _workspace_head(source)
        except (ValueError, OSError, TypeError) as error:
            raise RunnerUnavailable(f"Workspace replay unavailable: {error}") from error
    return runner


def _run_workload(replay, checked, case, case_dir, budget, limits):
    writer = _needs_workspace(checked)
    if writer != isinstance(replay, WorkspaceRunner):
        raise ValueError("Workspace-backed graphs require isolated capabilities outside data-only replay")
    if writer:
        _workspace_oracle(case)
    budget.pin_deployment(_deployment(limits))
    observation = replay(deepcopy(checked), deepcopy(case["input"]), case_dir, budget, deepcopy(limits))
    if not writer and budget.verified_deployments.keys() != observation["leaves"].keys():
        raise ValueError("Incomplete metered leaf deployment receipts")
    if not writer:
        # replay_graph admits only default views on the data-only runner.
        observation.setdefault("leaf_projections", limits["leaf_projections"])
    for path, pin in budget.verified_deployments.items():
        leaf = observation["leaves"][path]
        if any(k in leaf and leaf[k] != v for k, v in pin.items()):
            raise ValueError("Reported leaf differs from the metered deployment")
        leaf.update(pin)
    current = workflows.inspect_manifest(Path(checked["path"]), include_inventory=True)
    if any(current[k] != checked[k] for k in ("digest", "directories")):
        raise ValueError("Frozen workflow changed during replay")
    return observation


def _trial_arm_projections(original: dict, target: dict, policy: dict, spec: dict) -> dict:
    """Revalidate the actual compiled arm before projecting the source policy onto its paths."""
    if original != target:
        additions = tuple(slot["node"] for slot in spec.get("optional_nodes", {}).values()
                          if slot["node"].get("ref", {}).get("kind") == "agent")
        graph_contracts.validate_revision(
            original, target, source={"leaf_projections": policy}, additions=additions,
            preset_projections=workflows.preset_leaf_projections_for_root,
        )
    return graph_contracts.arm_projections(target, policy)


def workflow_replay(manifest: Path, spec: dict, scratch: Path, replay, budget, limits: dict,  # noqa: PLR0913, RUF100 - public call signature
                    *, tool_attempts: dict | None = None, source_composition: dict | None = None,
                    source: dict | None = None, seen_measurements: set[tuple[str, str]] | None = None) -> dict:
    """Measure final graph outputs; a model reply can neither score itself nor approve adoption."""

    limits = workflow_limits(spec, limits)
    scratch.mkdir(mode=0o700)
    checked = workflows.inspect_manifest(manifest, material=True, include_inventory=True)
    original = checked["composition"] if source_composition is None else source_composition
    projections = graph_contracts.revision_projections(
        original, spec.get("leaf_projections"), source=source,
        preset_projections=workflows.preset_leaf_projections_for_root,
    )
    if original["root"]["id"] != checked["composition"]["root"]["id"] or limits.get("leaf_projections", projections) != projections:
        raise ValueError("Replay limits differ from the source projection policy")
    limits["leaf_projections"] = _trial_arm_projections(original, checked["composition"], projections, spec)
    graph = replay_graph(checked, spec, projections=limits["leaf_projections"])
    tools = graph[2]
    bindings = [case.get("tool_receipts", {}) for case in spec["cases"]]
    if any(not isinstance(b, dict) or b.keys() != tools.keys() for b in bindings):
        raise ValueError("Every case requires a pinned replay receipt for every tool")
    rows: list[dict] = []
    if seen_measurements is None:
        seen_measurements = set()
    failure = None
    for index, case in enumerate(spec["cases"]):
        try:
            budget.remaining()
            before = budget.tokens
            case_dir = scratch / str(index)
            started = time.perf_counter()
            fixtures = _frozen_tool_results(tools, bindings[index], tool_attempts or {})
            expected_tools = {path: {"attempt": fixture["attempt"], "result_sha256": agent_sources.sha(fixture["result"])}
                              for path, fixture in fixtures.items()}
            observation = _run_workload(replay, checked, case, case_dir, budget, {**limits, "tool_results": fixtures})
            latency = time.perf_counter() - started
            budget.remaining(require_tokens=False)
            if observation.get("tools", {}) != expected_tools:
                raise ValueError("Incomplete frozen tool replay")
            for path, fixture in fixtures.items():
                observation["tools"][path]["result"] = fixture["result"]
            reports = _check_output_bindings(checked, case, observation)
            observation.update(manifest_sha256=checked["digest"], input_sha256=case_input_sha256(effective_input(case)),
                               case_id=case["id"], case_sha256=case_input_sha256(case["input"]))
            receipts = replay.execution_receipts if isinstance(replay, WorkspaceRunner) else None
            row = _case_measurement(observation, case, graph, limits, latency, host_receipts=receipts, report_inputs=reports)
            forge.record_measurements(seen_measurements, row.get("measurement_identities", ()))
            if row["cost"] != before - budget.tokens:
                raise ValueError("Incomplete graph cost receipt")
            write_immutable_record(case_dir / "observed.json", observation)
            rows.append(row)
            reason = row["reason"]
            if reason and not failure:
                failure = f"Case {case['id']}: {reason}"
        except (ValueError, OSError, KeyError, TypeError) as error:
            failure = f"Case {case['id']}: {error}"
            break
    complete = bool(rows) and [r["id"] for r in rows] == [c["id"] for c in spec["cases"]]
    result = {"snapshot": checked["manifest"]["root"]["digest"], "manifest_sha256": checked["digest"],
              "suite": manifest_sha256(spec),
              "cases": rows, "complete": complete, "reason": failure}
    write_immutable_record(scratch / "result.json", result)
    metrics = _metrics(rows) if complete else None
    return {"ref": manifest_sha256(result), "metrics": metrics, "reason": failure,
            "complete": complete, "path": str(scratch / "result.json"),
            "scores": [r["score"] for r in rows]}


def _confirmed_cases(replay: dict, spec: dict, snapshot: str, manifest: str):
    path = Path(replay["path"])
    result = parse_json(read_raw(path, 1_048_576).decode(), "Workflow replay result", finite=True)
    expected = [(case["id"], case["split"]) for case in spec["cases"]]
    if (manifest_sha256(result) != replay["ref"] or result["snapshot"] != snapshot
            or result["suite"] != manifest_sha256(spec) or result["manifest_sha256"] != manifest):
        raise ValueError("Workflow replay receipt differs from the pinned snapshot or suite")
    if (not expected or result["complete"] is not True
            or [(row["id"], row["split"]) for row in result["cases"]] != expected):
        raise ValueError(result.get("reason") or "Workflow replay has incomplete case coverage")
    for index, row in enumerate(result["cases"]):
        raw = read_raw(path.parent / str(index) / "observed.json", 16_777_216)
        observation = parse_json(raw.decode(), "Workflow case observation", finite=True)
        if (manifest_sha256(observation) != row["observation"] or observation["case_id"] != row["id"]
                or observation["manifest_sha256"] != result["manifest_sha256"]
                or observation["case_sha256"] != case_input_sha256(spec["cases"][index]["input"])
                or observation["input_sha256"] != case_input_sha256(effective_input(spec["cases"][index]))):
            raise ValueError("Workflow case observation changed before selection")
        yield path.parent / str(index), row, observation


def _measured_arm(directory: Path, arm: dict, checked: dict, spec: dict, limits: dict) -> dict:
    """Recompute every row from the frozen graph, prompts and observations, including failed cases."""
    limits = {**limits, "leaf_projections": graph_contracts.arm_projections(checked["composition"], limits["leaf_projections"])}
    graph = replay_graph(checked, spec, projections=limits["leaf_projections"])
    rows, actions = [], {}
    measurements: set[tuple[str, str]] = set()
    receipt = {"path": directory / "result.json", "ref": arm[directory.name + "_sha256"]}
    originals = _confirmed_cases(receipt, spec, checked["manifest"]["root"]["digest"], checked["digest"])
    for case, (case_dir, row, observation) in zip(spec["cases"], originals, strict=True):
        if "host_checks" in observation.get("host_observation", {}):
            _verify_workspace_archive(case_dir, observation["host_observation"])
        leaves = observation["leaves"]
        if not isinstance(leaves, dict) or not isinstance(observation["outputs"], dict):
            raise ValueError("Incomplete outputs or leaf receipts")
        for leaf in leaves.values():
            if not isinstance(leaf, dict) or agent_sources.sha(leaf["result"]) != leaf["result_sha256"]:
                raise ValueError("Leaf result differs from its receipt")
            if not isinstance(leaf.get("prompt"), str):
                raise ValueError("Missing original compiled prompt")
            prompt = leaf["prompt"].encode()
            if len(prompt) != leaf["prompt_bytes"] or hashlib.sha256(prompt).hexdigest() != leaf["prompt_sha256"]:
                raise ValueError("Leaf prompt differs from its receipt")
        reports = _check_output_bindings(checked, case, observation)
        measured = _case_measurement(observation, case, graph, limits, row["latency"],
                                     host_receipts=row.get("execution_receipts"), report_inputs=reports)
        if measured != row:
            raise ValueError("Replay row differs from the original measured outputs")
        forge.record_measurements(measurements, measured.get("measurement_identities", ()))
        rows.append(measured)
        if "pairs" in spec:
            quality_port, = case["quality"]
            answer = observation["outputs"].get(quality_port)
            target = case["quality"][quality_port]
            if target.get("oracle") in ("review_fault", "review_clean"):
                reports = _review_reports(answer)
                actions[case["id"]] = "preserve" if all(r["decision"] == "approve" for r in reports.values()) else "intervene"
            elif isinstance(answer, dict):
                actions[case["id"]] = _action(answer)
    correct = {r["id"] for r in rows if r["score"] == 1 and not r["reason"]}
    result = {"metrics": _metrics(rows), "failed": [r["id"] for r in rows if r["id"] not in correct],
              "measurement_identities": [list(key) for key in sorted(measurements)],
              "measurement_context": {r["id"]: r["measurement_context"] for r in rows if r["measurement_context"]},
              "scores": {r["id"]: r["score"] for r in rows},
              "required_failures": [r["id"] for r in rows if r["reason"]]}
    if pins := {r["id"]: r["counterfactual"] for r in rows if "counterfactual" in r}:
        result["counterfactuals"] = pins
    if "pairs" in spec:
        faulty, controls = zip(*spec["pairs"], strict=True)
        hits = [i for i in faulty if i in correct]
        alarms = [i for i in controls if actions.get(i) == "intervene"]
        result.update(hits=hits, misses=[i for i in faulty if i not in correct], false_alarms=alarms,
                      correct_controls=[i for i in controls if i in correct],
                      undecidable=[i for i in result["scores"] if actions.get(i) not in ("intervene", "preserve")],
                      recall=len(hits) / len(faulty), false_alarm_rate=len(alarms) / len(controls))
    return result


def timing_only(baseline: dict, candidate: dict, spec: dict) -> bool:
    """Identify equivalent arms whose latency difference exceeds the frozen tolerance."""
    return (baseline["nodes"] == candidate["nodes"] and baseline["prompt_bytes"] == candidate["prompt_bytes"]
            and baseline["cost"] == candidate["cost"]
            and abs(candidate["score"] - baseline["score"]) <= spec["score_tolerance"]
            and abs(candidate["latency"] - baseline["latency"]) > spec["latency_tolerance_seconds"])


def _confirmed_timing(baseline: dict, candidate: dict, spec: dict) -> bool:
    for arm in (baseline, candidate):
        repeat = arm.get("repeat", {})
        if "metrics" not in repeat or any(repeat.get(k) != arm.get(k) for k in (
                "failed", "required_failures", "hits", "false_alarms", "scores", "measurement_context")):
            return False
    before, after = baseline["repeat"]["metrics"], candidate["repeat"]["metrics"]
    faster = candidate["metrics"]["latency"] < baseline["metrics"]["latency"]
    return (timing_only(before, after, spec) and _repeat_within_limits(baseline, baseline, spec)
            and (after["latency"] < before["latency"]) == faster)


def _limits_met(metrics: dict, delta: dict, spec: dict) -> bool:
    # The per-leaf reservation and shared observer budget authorize measured execution.
    # A standalone comparison needs an explicit allowance to claim a more expensive gain.
    authorized = "max_leaf_tokens" in spec
    return (metrics["cost"] <= spec.get("max_cost", math.inf)
            and delta["cost"] <= spec.get("max_incremental_cost", math.inf if authorized or "max_cost" in spec else 0)
            and metrics["latency"] <= spec.get("max_latency_seconds", math.inf)
            and (authorized or "max_latency_seconds" in spec or delta["latency"] <= spec["latency_tolerance_seconds"]))


def _repeat_within_limits(baseline: dict, arm: dict, spec: dict) -> bool:
    # P and S can require a matched repeat even when neither needed one against I.
    # In that case the original incumbent is still the spending reference.
    metrics = arm.get("repeat", {}).get("metrics")
    if metrics is None:
        return True
    reference = baseline.get("repeat", {}).get("metrics", baseline["metrics"])
    delta = {k: metrics[k] - reference[k] for k in ("cost", "latency")}
    return metrics.get("reported_cost_complete", True) is True and _limits_met(metrics, delta, spec)


def _workflow_comparison(left: dict, right: dict, spec: dict) -> dict:
    baseline, candidate = left["metrics"], right["metrics"]
    fields = ("score", "cost", "latency", "prompt_bytes", "nodes")
    for arm in (baseline, candidate):
        for name in fields:
            value = arm.get(name, -1)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0 or (name == "score" and value > 1):
                raise ValueError(f"Invalid measured {name}")
    delta = {k: candidate[k] - baseline[k] for k in fields}
    if right["qualification"] == "rejected":
        reason = "Required or protected behavior failed on " + ", ".join(right["qualification_failures"])
        return {"verdict": "regression", "reason": reason, "deltas": delta}
    if right["qualification"] == "ineligible":
        return {"verdict": "ineligible", "reason": "No demonstrated success on every target objective", "deltas": delta}
    if (candidate.get("violations") or candidate.get("fabricated_allegations") or candidate.get("protected_regressions")
            or candidate.get("controls_intact", True) is not True or candidate.get("authorized", True) is not True
            or not _limits_met(candidate, delta, spec)):
        return {"verdict": "regression", "reason": "Safety, authorization or spending limit failed", "deltas": delta}
    if any(arm.get("reported_cost_complete", True) is not True for arm in (baseline, candidate)):
        return {"verdict": "inconclusive", "reason": "Missing measured spending", "deltas": delta}
    if abs(delta["score"]) > spec["score_tolerance"]:
        if delta["score"] > 0:
            return {"verdict": "quality_gain", "reason": "Strict end-to-end quality gain", "deltas": delta}
        return {"verdict": "regression", "reason": "End-to-end quality regressed", "deltas": delta}
    if left["qualification"] != "qualified":
        return {"verdict": "quality_gain", "reason": "Restored required or protected behavior", "deltas": delta}
    burden = [delta[k] for k in ("cost", "prompt_bytes", "nodes")]
    if abs(delta["latency"]) > spec["latency_tolerance_seconds"]:
        burden.append(delta["latency"])
    if max(burden) <= 0 and min(burden) < 0:
        return {"verdict": "parsimony_gain", "reason": "Equivalent quality with strictly lower burden", "deltas": delta}
    verdict = "inconclusive" if min(burden) < 0 else "higher_burden" if max(burden) > 0 else "equivalent"
    return {"verdict": verdict, "reason": "No demonstrated end-to-end gain", "deltas": delta,
            "burden_uncertain": verdict == "inconclusive"}


def workflow_verdict(baseline: dict, candidate: dict, spec: dict) -> tuple[bool, str, dict]:
    """Spend only within authorized limits, then prefer quality and Pareto improvements."""
    left, right = (_qualify_arm({"metrics": metrics}, spec) for metrics in (baseline, candidate))
    result = _workflow_comparison(left, right, spec)
    return result["verdict"] in {"quality_gain", "parsimony_gain"}, result["reason"], result["deltas"]


def _objective_results(arm: dict, spec: dict):
    if "pairs" in spec:
        hits = set(arm.get("hits", ())) - set(arm.get("failed", ()))
        for fault, _ in spec["pairs"]:
            yield "review_fault", fault in hits
    elif "cases" in spec:
        # Only a successful end-to-end case can witness its requested quality objectives.
        for case in spec["cases"]:
            passed = arm.get("scores", {}).get(case["id"]) == 1 and case["id"] not in arm.get("failed", ())
            objectives = set()
            for target in case.get("quality", {}).values():
                oracle = target if isinstance(target, dict) else {}
                kind = oracle.get("oracle") or _field_objective(target)
                if kind is not None:
                    objectives.add(forge.target_objective(kind, oracle, case.get("role")))
            for objective in objectives:
                yield objective, passed
    else:
        # A scalar comparison has one objective and no scheduled controls.
        score = arm["metrics"].get("score")
        yield "workflow", type(score) in (int, float) and score > 0


def _qualify_arm(arm: dict, spec: dict) -> dict:
    if "metrics" not in arm:
        return arm
    samples = [arm, arm["repeat"]] if "repeat" in arm else [arm]
    qualification = forge.objective_qualification(_objective_results(sample, spec) for sample in samples)
    if failed := _required_failures(samples, spec):
        qualification.update(qualification="rejected", qualification_failures=failed)
    return {**arm, **qualification}


def _required_failures(samples: list[dict], spec: dict) -> list[str]:
    controls = {control for _, control in spec.get("pairs", ())}
    controls.update(case["id"] for case in spec.get("cases", ()) if case.get("role") == "control")
    failures: set[str] = set()
    for sample in samples:
        failures.update(sample.get("required_failures", ()), controls.intersection(sample.get("failed", ())))
    return sorted(failures)


def _compare_arms(left: dict, right: dict, spec: dict, *, challengers: bool = False) -> dict:
    if "metrics" not in left or "metrics" not in right:
        return {"verdict": "inconclusive", "reason": left.get("error") or right.get("error") or "Missing measurement",
                "deltas": {}}
    comparison = _workflow_comparison(left, right, spec)
    protected = [case["id"] for case in spec.get("cases", ()) if case.get("protected", True)]
    lost = [case for case in protected if left["scores"][case] - right["scores"][case] > spec["score_tolerance"]]
    comparison["protected_regressions"] = lost
    gained = None
    if challengers:
        gained = [case for case in protected if right["scores"][case] - left["scores"][case] > spec["score_tolerance"]]
        comparison["protected_gains"] = gained
    if right["qualification"] != "qualified":
        return comparison
    if not _repeat_within_limits(left, right, spec):
        comparison.update(verdict="regression", reason="Confirmation exceeded frozen spending limits")
    elif left.get("measurement_context", {}) != right.get("measurement_context", {}):
        comparison.update(verdict="inconclusive", reason="Unmatched hardware or workload", burden_uncertain=False)
    elif lost or gained:
        verdict = forge.protected_verdict(comparison["verdict"], lost, gained)
        reason = "Protected behavior regressed on " + ", ".join(lost) if lost else "Protected behavior improved"
        comparison.update(verdict=verdict, reason=reason)
    elif (left["qualification"] == "qualified"
          and comparison["verdict"] != "regression" and timing_only(left["metrics"], right["metrics"], spec)
          and not _confirmed_timing(left, right, spec)):
        comparison.update(verdict="inconclusive", reason="Inconclusive latency-only comparison", burden_uncertain=True)
    return comparison


def _deletion_verdict(candidate: dict, deletion: dict, spec: dict) -> dict:
    comparison = _compare_arms(candidate, deletion, spec)
    if "metrics" in deletion and "metrics" in candidate:
        lost = sorted(set(deletion["failed"]) - set(candidate["failed"]))
        if lost:
            return {**comparison, "verdict": "keep", "witnesses": lost}
    verdict = {"parsimony_gain": "prune", "quality_gain": "prune",
               "regression": "keep", "higher_burden": "keep"}.get(comparison["verdict"], "inconclusive")
    return {**comparison, "verdict": verdict}


def assess_ablation(spec: dict, arms: dict, units: list[dict]) -> dict:
    """Compare authorized challengers independently. Optional probes are never a checklist of required keeps."""
    missing = {"error": "Missing replay arm"}
    arms = {label: _qualify_arm(arm, spec) for label, arm in arms.items()}
    measurements: set[tuple[str, str]] = set()
    for arm in arms.values():
        forge.record_measurements(measurements, arm.get("measurement_identities", ()))
        forge.record_measurements(measurements, arm.get("repeat", {}).get("measurement_identities", ()))
    # A diagnostic arm can witness a better alternative but cannot transfer its evidence to P.
    screened = () if "simplified" in arms else _screened_alternatives(spec, arms, ["baseline", "candidate"])
    baseline, candidate = arms.get("baseline", missing), arms.get("candidate", missing)
    decisions = [{"selector": selector, **_deletion_verdict(candidate, arms.get(f"deletion-{i}", missing), spec)}
                 for i, selector in enumerate(units)]
    comparisons = {"P-I": _compare_arms(baseline, candidate, spec)}
    simplified = arms.get(screened[0]) if len(screened) == 1 else arms.get("simplified")
    if simplified is not None:
        comparisons["S-I"] = _compare_arms(baseline, simplified, spec)
        # Incremental spending is always measured from the incumbent.
        comparisons["P-S"] = _compare_arms(simplified, candidate, {**spec, "max_incremental_cost": math.inf}, challengers=True)
    expected = {"baseline", "candidate", *(f"deletion-{i}" for i in range(len(units)))}
    if "simplified" in arms:
        expected.add("simplified")
    complete = arms.keys() == expected and all("metrics" in arm for arm in arms.values())
    incumbent_ok = baseline.get("qualification") == "qualified"
    winner, verdict = forge.select_winner(comparisons, incumbent_ok)
    chosen = comparisons["S-I" if winner == "simplified" else "P-I"]
    reason = chosen["reason"]
    if not complete:
        winner, verdict = None, "inconclusive"
        reason = next((a["error"] for a in arms.values() if "error" in a), "Incomplete scheduled measurements")
    elif winner is None:
        reason = "No conclusive winner across the measured arms"
    if len(screened) > 1:
        winner, verdict = None, "inconclusive"
        reason = "Multiple measured improvements cannot be ordered"
    elif winner == "simplified" and screened:
        reason = "A measured subtraction won but its exact manifest was not reserved for publication"
    return {"eligible": winner == "proposed" or (winner == "simplified" and not screened),
            "winner_arm": winner, "screened_simplifications": list(screened),
            "comparative_verdict": verdict, "comparisons": comparisons, "complete": complete,
            "reason": reason, "deltas": chosen["deltas"], "arms": arms, "units": decisions}


def workflow_arm_pin(checked: dict) -> dict:
    """File digests do not include empty directories. Freeze both for publication and cold replay."""
    return {"root": checked["manifest"]["root"], "manifest_sha256": checked["digest"],
            "tree_sha256": assets.canonical_sha256([checked["digest"], checked["directories"]])}


def _trial_manifest(path, arm):
    checked = workflows.inspect_manifest(path, material=True, include_inventory=True)
    if any(arm[k] != v for k, v in workflow_arm_pin(checked).items()):
        raise ValueError("Archived manifest differs from its pinned arm")
    return checked


def _all_workflow_resources(definition: dict) -> list[tuple[list[dict], dict]]:
    entries = [(definition["resources"], r) for r in definition["resources"]]
    for node in definition.get("nodes", ()):
        if isinstance(node.get("resources"), list):
            entries.extend((node["resources"], r) for r in node["resources"])
    return entries


def _editable_resources(definition: dict) -> set[str]:
    resources = [r for _, r in _all_workflow_resources(definition)]
    return {r["path"] for r in resources if r["kind"] == "instructions"} | {
        r["path"] + "/SKILL.md" for r in resources if r["kind"] == "skill"}


def _markdown_body_start(lines: list[str]) -> int:
    if lines and lines[0].rstrip("\r\n") == "---":
        end = next((i for i in range(1, len(lines)) if lines[i].rstrip("\r\n") == "---"), None)
        if end is None:
            raise ValueError("Unterminated Markdown frontmatter")
        return end + 1
    return 0


def _sections(text: str):
    """Yield exact source spans, leaving metadata, BOM and fenced examples intact."""
    lines = text.removeprefix("\ufeff").splitlines(keepends=True)
    start = _markdown_body_start(lines)
    heading = None
    seen = set()
    fence = ""
    for i in range(start, len(lines)):
        line = lines[i].rstrip("\r\n")
        if fence:
            if re.fullmatch(r" {0,3}" + fence[0] + "{" + str(len(fence)) + r",}[ \t]*", line):
                fence = ""
            continue
        marker = re.match(r" {0,3}(`{3,}|~{3,})", line)
        if marker:
            fence = marker.group(1)
            continue
        match = re.fullmatch(r" {0,3}##(?:[ \t]+(.*)|$)", line)
        if match:
            title = re.sub(r"(?:^|[ \t]+)#+$", "", (match.group(1) or "").strip()).strip()
            if not title or title in seen:
                raise ValueError("Section deletion requires unique nonempty headings")
            before = "".join(lines[start:i])
            if before.strip():
                yield heading, before
            heading, start = title, i
            seen.add(title)
    before = "".join(lines[start:])
    if before.strip():
        yield heading, before


def _optional_node_units(definition: dict, slots):
    nodes = {n["id"]: n for n in definition["nodes"]}
    if not isinstance(slots, dict):
        raise ValueError("Expected a mapping of optional workflow nodes")
    for name, slot in sorted(slots.items()):
        if not isinstance(slot, dict) or not isinstance(slot.get("node"), dict) or slot["node"].get("id") != name:
            raise ValueError("Optional node selector differs from its declared node ID")
        if name in nodes:
            if nodes[name] != slot["node"]:
                raise ValueError("Optional node differs from its declared before image")
            yield {"selector": {"optional_node": name, "before_sha256": canonical_sha256(slot)},
                   "patch": {"operation": "remove", "optional_node": name}}


def ablation_units(manifest: Path, spec: dict, *, baseline: Path | None = None, implicit: bool = False) -> list[dict]:
    """Inventory one-unit deletions from the complete candidate in stable source order."""
    checked = workflows.inspect_manifest(manifest)
    root = checked["manifest"]["root"]
    original = workflows.library(manifest / "assets").get(root["id"], root["version"])
    definition = original["definition"]
    paths = spec.get("editable_text", [])
    editable = _editable_resources(definition)
    declared = set(editable)
    if baseline is not None:
        incumbent = workflows.inspect_manifest(baseline)["manifest"]["root"]
        prior = workflows.library(baseline / "assets").get(incumbent["id"], incumbent["version"])
        declared.update(_editable_resources(prior["definition"]))
    if (not isinstance(paths, list) or len(set(paths)) != len(paths)
            or not set(paths) <= declared or root["id"] != spec["workflow"]):
        raise ValueError("Ablation inventory differs from the declared editable root resources")
    units = []
    for path in sorted(editable.intersection(paths)):
        text = (Path(original["path"]) / path).read_bytes().decode()
        try:
            sections = list(_sections(text))
        except ValueError:
            if implicit:
                continue  # Ambiguous headings cannot supply a diagnostic section selector.
            raise
        for heading, before in sections:
            if text.count(before) != 1 or original["files"][path]["executable_bits"]:
                if implicit:
                    continue
                raise ValueError("Section deletion needs an unambiguous editable before image")
            units.append({"selector": {"path": path, "section": heading,
                                       "before_sha256": hashlib.sha256(before.encode()).hexdigest()},
                          "patch": {"path": path, "before": before, "after": ""}})
    units.extend(_optional_node_units(definition, spec.get("optional_nodes", {})))
    return units


def scheduled_probes(baseline: Path, candidate: Path, spec: dict, *, simplified: bool) -> list[dict]:
    """Resolve only the host's chosen probes. An explicit subtraction needs no extra deletion sweep."""
    selected = spec.get("subtraction_probes")
    if selected == [] or (selected is None and (simplified or "pairs" not in spec)):
        return []
    units = ablation_units(candidate, spec, baseline=baseline, implicit=selected is None)
    if selected is not None:
        if not isinstance(selected, list) or len(set(map(canonical_sha256, selected))) != len(selected):
            raise ValueError("Expected unique subtraction probe selectors")
        choices = {canonical_sha256(unit["selector"]): unit for unit in units}
        if any(canonical_sha256(selector) not in choices for selector in selected):
            raise ValueError("Subtraction probe differs from its declared before image")
        return [choices[canonical_sha256(selector)] for selector in selected]
    # Paired suites with editable surfaces can screen one changed section and one adjacent
    # control, preferring a declared optional leaf. No unbounded enumeration of replay arms.
    original = workflows.inspect_manifest(baseline)["manifest"]["root"]
    before = workflows.library(baseline / "assets").get(original["id"], original["version"])
    bundle = Path(before["path"])
    changed = control = None
    for unit in units:
        patch = unit["patch"]
        if "optional_node" in patch:
            control = unit
            break
        source = bundle / patch["path"]
        if not source.is_file() or patch["before"].encode() not in source.read_bytes():
            changed = changed or unit
        else:
            control = control or unit
    return [unit for unit in (changed, control) if unit is not None]


def _update_text_resources(bundle, definition, name, raw, remove_empty) -> None:
    entries = _all_workflow_resources(definition)
    # A headingless instruction is one unit. Its empty declaration cannot compile.
    if remove_empty:
        matching = [(container, r) for container, r in entries if r["path"] == name]
        if not matching or any(r["kind"] != "instructions" for _, r in matching):
            raise ValueError("Empty text would also remove protected material")
        for container, resource in matching:
            container.remove(resource)
        for node in definition.get("nodes", ()):
            if node.get("resources") == []:
                del node["resources"]
        (bundle / name).unlink()
        return
    for _, resource in entries:
        if resource["path"] == name:
            resource["sha256"] = hashlib.sha256(raw).hexdigest()
        elif resource["path"] + "/SKILL.md" == name:
            resource["digest"] = digest_tree(bundle / resource["path"])[0]


def _apply_text_patch(bundle, original, definition, patch, spec) -> None:
    name, before, after = (patch[k] for k in ("path", "before", "after"))
    eligible = _editable_resources(definition)
    if name not in eligible.intersection(spec.get("editable_text", ())) or original["files"][name]["executable_bits"]:
        raise ValueError("Patch target is outside declared editable instruction or Skill text")
    text = (bundle / name).read_bytes().decode()
    if (not isinstance(before, str) or not isinstance(after, str) or not before or before == after
            or text.count(before) != 1 or "\0" in after):
        raise ValueError("An unambiguous edit with its exact before image is required")
    revised = text.replace(before, after, 1)
    raw = revised.encode()
    if len(raw) > _EDITABLE_TEXT_LIMIT:
        raise ValueError("Candidate text exceeds capacity")
    (bundle / name).write_bytes(raw)
    _update_text_resources(bundle, definition, name, raw, not revised.removeprefix("\ufeff").strip() and not after)


def _rewire_optional_ports(nodes, slot, operation) -> None:
    node, consumers = slot["node"], slot["consumers"]
    name = node["id"]
    ports = slot.get("ports", {})
    if not isinstance(ports, dict) or not ports.keys() <= set(consumers):
        raise ValueError("Optional-node port wiring requires declared consumers")
    for consumer, port in ports.items():
        target = nodes[consumer]
        if target.get("ref", {}).get("kind") != "agent" or target["role"] == "reviewer" or "required_flow_map" in target:
            raise ValueError("Optional nodes cannot replace a protected review or verifier input")
        bypass = node["inputs"]["task"]
        connected = {"node": name, "output": "result"}
        before, after = (connected, bypass) if operation == "remove" else (bypass, connected)
        if target["inputs"].get(port) != before:
            raise ValueError("Optional-node port differs from the exact before image")
        target["inputs"][port] = deepcopy(after)


def _apply_node_patch(state, scratch, definition, patch, slots) -> None:
    slot = slots.get(patch["optional_node"])
    if not isinstance(slot, dict):
        raise ValueError("Node is outside the suite's declared optional nodes")
    node, consumers = slot["node"], slot["consumers"]
    nodes = {n["id"]: n for n in definition["nodes"]}
    name = node["id"]
    if (name != patch["optional_node"] or node.get("ref", {}).get("kind") != "agent" or node["role"] == "reviewer"
            or set(node) != {"id", "depends_on", "inputs", "permissions", "ref", "role"}
            or node["permissions"]["write"] or node["permissions"]["shell"] or node["permissions"]["network"]
            or not set(consumers) <= nodes.keys() or name in consumers
            or any(nodes[c].get("operation") == "tool" for c in consumers)
            or any(not set(node["depends_on"]) <= set(nodes[c]["depends_on"]) for c in consumers)
            or any(v.get("node") == name for v in definition["outputs"].values())):
        raise ValueError("Optional node would change protected gates, outputs or authority")
    _rewire_optional_ports(nodes, slot, patch["operation"])
    if patch["operation"] == "remove" and nodes.get(name) == node:
        if {k for k, n in nodes.items() if name in n["depends_on"]} != set(consumers):
            raise ValueError("Optional-node wiring differs from the declared before image")
        definition["nodes"].remove(nodes[name])
        for consumer in consumers:
            nodes[consumer]["depends_on"].remove(name)
    elif patch["operation"] == "add" and name not in nodes:
        ref = node["ref"]
        if state is None:
            raise ValueError("Adding a node requires its installed definition")
        agent = agent_definitions.library(state.root).get(ref["id"], ref["version"])
        agent_definitions.library(scratch).import_bundle(Path(agent["path"]), expected_digest=ref["digest"])
        definition["nodes"].append(deepcopy(node))
        for consumer in consumers:
            nodes[consumer]["depends_on"].append(name)
    else:
        raise ValueError("Optional-node operation differs from its before image")


def _check_node_resource_rewrite(current_nodes: list[dict], edited_nodes: Any) -> None:
    if not isinstance(edited_nodes, list) or any(not isinstance(node, dict) for node in edited_nodes):
        raise ValueError("Invalid observer node list")
    by_id = {node["id"]: node for node in current_nodes if isinstance(node, dict) and "id" in node}
    for node in edited_nodes:
        prior = by_id.get(node.get("id"))
        if prior is None:
            if "resources" in node:
                raise ValueError(f"Observer edit cannot attach node-scoped resources to new node {node.get('id')}")
        elif node.get("resources") != prior.get("resources"):
            raise ValueError(f"Observer edit cannot change node-scoped resources on {node.get('id')}")


def observer_candidate(state: State | None, manifest: Path, scratch: Path, patch: dict, spec: dict,
                       *, source: dict | None = None) -> dict:
    checked = workflows.inspect_manifest(manifest, material=True)
    root = checked["manifest"]["root"]
    # Revision, compilation and publication happen against a private copy of the original assets.
    shutil.copytree(manifest / "assets", scratch, symlinks=True)
    library = workflows.library(scratch)
    original = library.get(root["id"], root["version"])
    definition = deepcopy(original["definition"])
    if original["digest"] != root["digest"] or root["id"] != spec["workflow"]:
        raise ValueError("Replay target differs from the selected workflow")
    major, minor, number = root["version"].split(".")
    definition["version"] = f"{major}.{minor}.{int(number) + 1}"
    bundle = scratch.parent / "revision"
    library.export(root["id"], root["version"], bundle)
    edits = patch["edits"] if set(patch) == {"edits"} else [patch]
    if not isinstance(edits, list) or not edits:
        raise ValueError("Expected one nonempty candidate change set")
    additions = []
    for edit in edits:
        if not isinstance(edit, dict):
            raise ValueError("Invalid observer edit")
        if set(edit) == {"path", "before", "after"}:
            _apply_text_patch(bundle, original, definition, edit, spec)
        elif set(edit) == {"operation", "optional_node"}:
            _apply_node_patch(state, scratch, definition, edit, spec.get("optional_nodes", {}))
            if edit["operation"] == "add":
                additions.append(spec["optional_nodes"][edit["optional_node"]]["node"])
        elif set(edit) == {"nodes"}:
            _check_node_resource_rewrite(definition["nodes"], edit["nodes"])
            definition["nodes"] = deepcopy(edit["nodes"])
        elif set(edit) == {"nodes", "outputs"}:
            _check_node_resource_rewrite(definition["nodes"], edit["nodes"])
            definition.update(deepcopy(edit))
        else:
            raise ValueError("Observer response contains an unsupported edit")
    (bundle / "workflow.json").write_bytes(canonical_json_bytes(definition) + b"\n")
    library.import_bundle(bundle)
    skill_root = scratch / "leaf-skills" if checked["composition"].get("leaf_skills") else None
    candidate = workflows.prepare_manifest(scratch, root["id"], definition["version"], checked["manifest"]["grant"],
                                           scratch.parent / "candidate-manifest", leaf_skill_root=skill_root)
    compiled = workflows.inspect_manifest(Path(candidate["path"]), material=True, include_inventory=True)
    graph_contracts.validate_revision(
        checked["composition"], compiled["composition"],
        projections=spec.get("leaf_projections"), source=source, additions=tuple(additions),
        preset_projections=workflows.preset_leaf_projections_for_root,
    )
    return compiled


def adopt_skill(state: State, project_id: str, baseline_run: str, candidate_run: str,
                approval: skill_assets.HeadDecision) -> dict:
    """Adopt a compared Skill evaluation run with the operator's expected revision and reason."""
    comparison = compare(state, project_id, baseline_run, candidate_run)
    if not comparison["eligible"]:
        raise ValueError("Candidate is not eligible: " + "; ".join(comparison["reasons"]))
    candidate = skill_assets.get(state, project_id, comparison["candidate"])
    change = skill_assets.HeadChange(
        approval.expected_revision, "adopt", approval.reason,
        expected_digest=comparison["baseline"], evidence=[baseline_run, candidate_run],
    )
    return skill_assets.move_head(state, project_id, candidate["name"], comparison["candidate"], change)


def _read_trial_arm(path, arm, spec, limits, deletion):
    checked = _trial_manifest(path, arm)
    if deletion is not None:
        candidate, unit = deletion
        with tempfile.TemporaryDirectory() as temp:
            graph = workflows.inspect_manifest(candidate, material=True)["composition"]
            policy = graph_contracts.arm_projections(graph, limits["leaf_projections"])
            expected = observer_candidate(None, candidate, Path(temp) / "assets", unit["patch"], spec,
                                          source={"leaf_projections": policy})
            if workflow_arm_pin(checked) != workflow_arm_pin(expected):
                raise ValueError("Deletion manifest differs from the exact single-unit edit")
    measured = _measured_arm(path.parent / "replay", arm, checked, spec, limits)
    if "repeat_sha256" in arm:
        measured["repeat"] = _measured_arm(path.parent / "repeat", arm, checked, spec, limits)
    return measured


def trial_inputs(manifests: dict, spec: dict, source: dict | None) -> dict:
    baseline = manifests["baseline"]
    root = baseline["manifest"]["root"]
    if (root["id"] != spec["workflow"]
            or (source is not None and (source["snapshot"] != root["digest"] or source["manifest_sha256"] != baseline["digest"]))):
        raise ValueError("Baseline differs from the trial workflow or reserved snapshot")
    projections = graph_contracts.revision_projections(
        baseline["composition"], spec.get("leaf_projections"), source=source,
        preset_projections=workflows.preset_leaf_projections_for_root,
    )
    for checked in manifests.values():
        policy = _trial_arm_projections(baseline["composition"], checked["composition"], projections, spec)
        replay_graph(checked, spec, projections=policy)
    return projections


def _screened_alternatives(spec: dict, arms: dict, labels: list[str]) -> tuple[str, ...]:
    def improves(label, reference):
        return reference in arms and _compare_arms(arms[reference], arms[label], spec)["verdict"] in {"parsimony_gain", "quality_gain"}

    better = [label for label in arms.keys() - set(labels) if all(improves(label, ref) for ref in labels)]
    best = [label for label in better if all(improves(label, ref) for ref in better if ref != label)]
    return tuple(sorted(best or better))


def _ablation_index(archive: Path, archive_sha256: str) -> dict:
    raw = read_raw(archive, 1_048_576)
    if hashlib.sha256(raw).hexdigest() != archive_sha256:
        raise ValueError("Ablation archive SHA-256 mismatch")
    return parse_json(raw.decode(), "Ablation archive", finite=True, bounded=True)


def ablation_report(suite: Path, archive: Path, archive_sha256: str) -> dict:
    """Reconstruct the inventory and grade the operator-pinned archive offline."""
    index = _ablation_index(archive, archive_sha256)
    suite_sha, spec = workflow_suite(suite, index["suite_sha256"])
    if index["evaluator_sha256"] != spec["evaluator_sha256"]:
        raise ValueError("Ablation archive differs from the current workflow evaluator")
    if index["oracle_sha256"] != forge.workload_oracle_sha256():
        raise ValueError("Ablation archive differs from the current workload oracle")
    if (suite_sha != index["suite_sha256"] or index["format"] != "workflow-ablation"
            or index["challengers"] not in (["candidate"], ["candidate", "simplified"])):
        raise ValueError("Archive differs from the workflow suite or arm schedule")
    limits = index["limits"]
    if (type(limits["max_prompt_bytes"]) is not int or not 0 < limits["max_prompt_bytes"] <= spec.get("max_prompt_bytes", math.inf)
            or type(limits["max_concurrency"]) is not int or limits["max_concurrency"] <= 0
            or limits["max_leaf_tokens"] != spec["max_leaf_tokens"] or limits.get("endpoint") != spec.get("replay_endpoint")
            or limits["requested_isolation"] != _isolation(spec.get("requested_isolation", {}))
            or any(limits.get(k) != spec.get(k) for k in _DEPLOYMENT)):
        raise ValueError("Ablation limits differ from the frozen suite")
    directory = archive.absolute().parent
    labels = ["baseline", *index["challengers"]]
    paths = {label: check_input_path(directory / label / "manifest", directory) for label in labels}
    source = index["source"]
    projections = trial_inputs({label: workflows.inspect_manifest(path, material=True) for label, path in paths.items()}, spec, source)
    if limits["leaf_projections"] != projections:
        raise ValueError("Archived projection policy differs from the frozen source")
    candidate = paths["candidate"]
    units = scheduled_probes(paths["baseline"], candidate, spec, simplified="simplified" in labels)
    selectors = [unit["selector"] for unit in units]
    scheduled = {**dict.fromkeys(labels), **{f"deletion-{i}": unit for i, unit in enumerate(units)}}
    if selectors != index["units"] or not isinstance(index["arms"], dict) or index["arms"].keys() != scheduled.keys():
        raise ValueError("Archive differs from the scheduled arms or selectors")
    arms = {}
    for label, unit in scheduled.items():
        try:
            arm = index["arms"].get(label, {})
            if not isinstance(arm, dict):
                raise ValueError(f"Invalid {label} replay receipt")
            if "replay_sha256" not in arm:
                details = arm.get("error") or "missing replay receipt"
                raise ValueError(f"Incomplete {label}: {details}")
            path = check_input_path(directory / label / "manifest", directory)
            deletion = (candidate, unit) if unit is not None else None
            arms[label] = _read_trial_arm(path, arm, spec, limits, deletion)
        except (KeyError, TypeError, ValueError, OSError) as error:
            arms[label] = {"error": str(error)}
    return {**assess_ablation(spec, arms, selectors), "suite_sha256": suite_sha, "archive_sha256": archive_sha256,
            "source": source, "receipts": index["arms"], "oracle_sha256": index["oracle_sha256"],
            "evaluator_sha256": index["evaluator_sha256"]}
