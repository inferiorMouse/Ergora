"""Frozen evaluation inputs and candidate-bound evidence, independent of generators."""

import errno
import hashlib
import json
import math
import re
import sys
import tempfile
import time
import uuid
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

import ergora.definitions.skills as skill_assets
from ergora.configuration import validation as contracts
from ergora.definitions.bundles import parse_json
from ergora.evidence import agent_sources
from ergora.runtime.process import processes
from ergora.storage.assets import check_input_path, read_raw, write_immutable_record
from ergora.storage.state import State, now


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


def _workflow_prompt_policy(spec, order) -> None:
    if "pairs" in spec or "max_prompt_bytes" in spec:
        cap = spec.get("max_prompt_bytes", 16_384)
        if type(cap) is not int or cap <= 0:
            raise ValueError("Replay requires a positive compiled prompt byte cap")
    if "pairs" in spec:
        if not isinstance(spec.get("model_revision"), str) or not spec["model_revision"].strip():
            raise ValueError("Paired replay needs a pinned model_revision")
        if order is not None and order != ["nodes", "prompt_bytes", "latency"]:
            raise ValueError("Paired replay ranks nodes, prompt_bytes and latency in order")


def _workflow_policy(spec: dict) -> None:
    for field in ("score_tolerance", "latency_tolerance_seconds"):
        value = spec[field]
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError(f"Invalid frozen {field}")
    if type(spec["max_leaf_tokens"]) is not int or spec["max_leaf_tokens"] < 1:
        raise ValueError("Replay requires a positive fixed token cap per leaf")
    if spec["score_tolerance"] > 1:
        raise ValueError("Score equivalence tolerance exceeds the evaluator range")
    order = spec.get("simplicity_order")
    if order is not None and (not isinstance(order, list) or len(order) != 3
                              or set(order) != {"nodes", "prompt_bytes", "latency"}):
        raise ValueError("Simplicity order must rank nodes, prompt_bytes and latency")
    _workflow_prompt_policy(spec, order)


def workflow_suite(path: Path, digest: str | None = None) -> tuple[str, dict]:
    """Pin the complete public benchmark, scorer implementation and comparison policy."""
    raw = agent_sources.artifact(path.absolute().parent, path.name, 1_048_576)
    actual = hashlib.sha256(raw).hexdigest()
    if digest is not None and actual != digest:
        raise ValueError("Registered workflow suite or benchmark bytes changed")
    spec = parse_json(raw.decode(), "Workflow replay suite", finite=True, bounded=True)
    if not isinstance(spec, dict) or spec.get("format") != "workflow-replay" or spec.get("partial"):
        raise ValueError("A complete workflow replay suite is required")
    if spec.get("evaluator_sha256") != hashlib.sha256(Path(__file__).read_bytes()).hexdigest():
        raise ValueError("Pinned workflow evaluator bytes changed")
    _workflow_policy(spec)
    validate_disjoint_cases(spec)
    for case in spec["cases"]:
        if (not isinstance(case.get("required"), dict) or not case["required"]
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
        for case, action in ((faulty, "intervene"), (clean, "preserve")):
            answer = case["quality"][quality_port]
            if not isinstance(answer, dict) or answer.get("summary") != action:
                raise ValueError(f"Pair order must match the intervene and preserve quality.{quality_port} targets")
        seen.update(pair)
    if seen != cases.keys():
        raise ValueError("Every case must occur in exactly one pair")


def _output_matches(outputs: dict, expected: dict) -> list[bool]:
    return [key in outputs and manifest_sha256({"value": outputs[key]}) == manifest_sha256({"value": value})
            for key, value in expected.items()]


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


def replay_graph(checked: dict, spec: dict):
    nodes = checked["composition"]["instances"]
    leaves = {n["path"]: n for n in nodes if n["kind"] == "agent"}
    reviews = {path for path, n in leaves.items() if n["role"] == "reviewer" and n.get("review_requirement", "required") == "required"}
    producers = {path for path, n in leaves.items() if n["role"] != "reviewer"}
    if {leaves[p]["ref"]["digest"] for p in producers} & {leaves[p]["ref"]["digest"] for p in reviews}:
        raise ValueError("A producer cannot supply its own required approval")
    tools = {n["path"]: n for n in nodes if n["kind"] == "tool"}
    if not reviews or not producers or any(n["kind"] not in {"workflow", "agent", "join", "tool"} for n in nodes):
        raise ValueError("Full replay needs producing agents and an independent required reviewer")
    producer_path = None
    if "pairs" in spec:
        quality_port = _paired_quality_port(spec)
        by_path = {node["path"]: node for node in nodes}
        path, port = "root", quality_port
        while by_path[path]["kind"] == "workflow":
            binding = by_path[path]["outputs"].get(port, {})
            if "node" not in binding:
                raise ValueError(f"Paired quality.{quality_port} must come from a producer")
            path, port = path + "/" + binding["node"], binding["output"]
        if path not in producers or port != "result":
            raise ValueError(f"Paired quality.{quality_port} must come from a producer")
        producer_path = path
    return leaves, reviews, tools, producer_path


def _case_measurement(observation, case, graph, limits, latency):
    leaves, reviews, tools, producer_path = graph
    attempts = observation["leaves"]
    if observation["status"] != "completed" or attempts.keys() != leaves.keys():
        raise ValueError("Incomplete graph execution")
    recorded_tools = observation.get("tools", {})
    if (recorded_tools.keys() != tools.keys() or
            any(t["attempt"] != case["tool_receipts"][p] for p, t in recorded_tools.items())):
        raise ValueError("Incomplete frozen tool replay")
    outputs = observation["outputs"]
    if producer_path is not None:
        if any(attempts[p]["result"].get("decision") not in ("approve", "request-changes") for p in reviews):
            raise ValueError("Missing required review receipt")
        quality_port, = case["quality"]
        if not all(_output_matches(outputs, {quality_port: attempts[producer_path]["result"]})):
            raise ValueError("Paired decision differs from its producer receipt")
    reason = None
    if any(attempts[p]["result"].get("decision") != "approve" for p in reviews):
        reason = "Missing required independent approval"
    elif not all(_output_matches(outputs, case["required"])):
        reason = "Required end-to-end outputs failed"
    sizes = [a["prompt_bytes"] for a in attempts.values()]
    costs = [a["tokens"] for a in attempts.values()]
    if (any(type(size) is not int or not 0 < size <= limits["max_prompt_bytes"] for size in sizes)
            or any(type(cost) is not int or not 0 < cost <= limits["max_leaf_tokens"] for cost in costs)
            or type(latency) not in (int, float) or not math.isfinite(latency) or latency < 0):
        raise ValueError("Incomplete graph cost, prompt or timing records")
    quality = _output_matches(outputs, case["quality"])
    return dict(id=case["id"], split=case["split"], score=sum(quality)/len(quality), latency=latency,
                cost=sum(costs), prompt_bytes=sum(sizes), nodes=len(sizes) + len(tools), reason=reason,
                observation=manifest_sha256(observation))


def _metrics(rows: list[dict]) -> dict:
    values: dict[str, float] = {k: sum(r[k] for r in rows) for k in ("score", "cost", "latency", "prompt_bytes", "nodes")}
    values["score"] /= len(rows)
    return values


def workflow_replay(manifest: Path, spec: dict, scratch: Path, replay, budget, limits: dict,  # noqa: PLR0913, RUF100 - public call signature
                    *, tool_attempts: dict | None = None) -> dict:
    """Measure final graph outputs; a model reply can neither score itself nor approve adoption."""
    from ergora.definitions import workflows

    if "pairs" in spec or "max_prompt_bytes" in spec:
        limits = {**limits, "max_prompt_bytes": min(limits["max_prompt_bytes"], spec.get("max_prompt_bytes", 16_384))}
    scratch.mkdir()
    checked = workflows.inspect_manifest(manifest, material=True)
    graph = replay_graph(checked, spec)
    tools = graph[2]
    bindings = [case.get("tool_receipts", {}) for case in spec["cases"]]
    if any(not isinstance(b, dict) or b.keys() != tools.keys() for b in bindings):
        raise ValueError("Every case requires a pinned replay receipt for every tool")
    rows: list[dict] = []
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
            observation = replay(checked, case["input"], case_dir, budget, {**limits, "tool_results": fixtures})
            latency = time.perf_counter() - started
            budget.remaining()
            if observation.get("tools", {}) != expected_tools:
                raise ValueError("Incomplete frozen tool replay")
            if "pairs" in spec:
                observation.update(manifest_sha256=checked["digest"], input_sha256=case_input_sha256(effective_input(case)))
            row = _case_measurement(observation, case, graph, limits, latency)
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
    result = {"snapshot": checked["manifest"]["root"]["digest"], "suite": manifest_sha256(spec),
              "cases": rows, "complete": complete, "reason": failure}
    write_immutable_record(scratch / "result.json", result)
    metrics = _metrics(rows) if complete else None
    return {"ref": manifest_sha256(result), "metrics": metrics, "reason": failure,
            "complete": complete, "path": str(scratch / "result.json"),
            "scores": [r["score"] for r in rows]}


def _confirmed_cases(replay: dict, spec: dict, snapshot: str):
    path = Path(replay["path"])
    result = parse_json(read_raw(path, 1_048_576).decode(), "Workflow replay result", finite=True)
    expected = [(case["id"], case["split"]) for case in spec["cases"]]
    if manifest_sha256(result) != replay["ref"] or result["snapshot"] != snapshot or result["suite"] != manifest_sha256(spec):
        raise ValueError("Workflow replay receipt differs from the pinned snapshot or suite")
    if (not expected or result["complete"] is not True
            or [(row["id"], row["split"]) for row in result["cases"]] != expected):
        raise ValueError(result.get("reason") or "Workflow replay has incomplete case coverage")
    for index, row in enumerate(result["cases"]):
        raw = read_raw(path.parent / str(index) / "observed.json", 16_777_216)
        observation = parse_json(raw.decode(), "Workflow case observation", finite=True)
        if manifest_sha256(observation) != row["observation"]:
            raise ValueError("Workflow case observation changed before selection")
        yield row, observation


def confirm_workflow_replay(replay: dict, spec: dict, snapshot: str) -> None:
    """Reopen every case archive before selection."""
    for _ in _confirmed_cases(replay, spec, snapshot):
        pass


def _paired_arm(directory: Path, arm: dict, checked: dict, spec: dict, limits: dict) -> dict:
    graph = replay_graph(checked, spec)
    rows, actions, correct_answers = [], {}, set()
    receipt = {"path": directory / "result.json", "ref": arm[directory.name + "_sha256"]}
    originals = _confirmed_cases(receipt, spec, checked["manifest"]["root"]["digest"])
    for case, (row, observation) in zip(spec["cases"], originals, strict=True):
        if (observation["manifest_sha256"] != checked["digest"]
                or observation["input_sha256"] != case_input_sha256(effective_input(case))):
            raise ValueError("Observation differs from the pinned arm or input")
        leaves = observation["leaves"]
        if not isinstance(leaves, dict) or not isinstance(observation["outputs"], dict):
            raise ValueError("Incomplete paired outputs or leaf receipts")
        for leaf in leaves.values():
            if not isinstance(leaf, dict) or not isinstance(leaf.get("prompt"), str):
                raise ValueError("Missing original compiled prompt")
            prompt = leaf["prompt"].encode()
            if (leaf["model_revision"] != spec["model_revision"] or len(prompt) != leaf["prompt_bytes"]
                    or hashlib.sha256(prompt).hexdigest() != leaf["prompt_sha256"]
                    or agent_sources.sha(leaf["result"]) != leaf["result_sha256"]):
                raise ValueError("Leaf deployment, prompt or result differs from its receipt")
        measured = _case_measurement(observation, case, graph, limits, row["latency"])
        if measured != row:
            raise ValueError("Replay row differs from the original measured outputs")
        rows.append(measured)
        if measured["score"] == 1:
            correct_answers.add(case["id"])
        quality_port, = case["quality"]
        answer = observation["outputs"][quality_port]
        actions[case["id"]] = answer.get("summary") if isinstance(answer, dict) else None
    correct = {r["id"] for r in rows if r["score"] == 1 and not r["reason"]}
    faulty, controls = zip(*spec["pairs"], strict=True)
    hits = [i for i in faulty if i in correct_answers]
    alarms = [i for i in controls if actions[i] == "intervene"]
    return {"metrics": _metrics(rows), "failed": [r["id"] for r in rows if r["id"] not in correct],
            "required_failures": [r["id"] for r in rows if r["reason"]],
            "hits": hits, "misses": [i for i in faulty if i not in correct_answers], "false_alarms": alarms,
            "correct_controls": [i for i in controls if i in correct_answers],
            "undecidable": [i for i, action in actions.items() if action not in ("intervene", "preserve")],
            "recall": len(hits) / len(faulty), "false_alarm_rate": len(alarms) / len(controls)}


def timing_only(baseline: dict, candidate: dict, spec: dict) -> bool:
    """Identify equivalent arms whose latency difference exceeds the frozen tolerance."""
    return (baseline["nodes"] == candidate["nodes"] and baseline["prompt_bytes"] == candidate["prompt_bytes"]
            and abs(candidate["score"] - baseline["score"]) <= spec["score_tolerance"]
            and abs(candidate["latency"] - baseline["latency"]) > spec["latency_tolerance_seconds"])


def _confirmed_timing(baseline: dict, candidate: dict, spec: dict) -> bool:
    for arm in (baseline, candidate):
        repeat = arm.get("repeat", {})
        if any(repeat.get(k) != arm[k] for k in ("failed", "required_failures", "hits", "false_alarms")):
            return False
    before, after = baseline["repeat"]["metrics"], candidate["repeat"]["metrics"]
    faster = candidate["metrics"]["latency"] < baseline["metrics"]["latency"]
    return (timing_only(before, after, spec) and after["cost"] <= before["cost"]
            and (after["latency"] < before["latency"]) == faster)


def _deletion_cost_verdict(candidate, deletion, spec, comparison) -> dict:
    simpler, reason, delta = comparison
    if delta["cost"] > 0:
        return {"verdict": "keep", "reason": "Deletion increased metered tokens", "deltas": delta}
    if timing_only(candidate["metrics"], deletion["metrics"], spec) and _confirmed_timing(candidate, deletion, spec):
        return {"verdict": "prune" if simpler else "keep", "reason": "Confirmed latency difference", "deltas": delta}
    if simpler and (delta["nodes"] != 0 or delta["prompt_bytes"] != 0 or delta["cost"] < 0):
        return {"verdict": "prune", "reason": reason, "deltas": delta}
    if delta["cost"] < 0 and delta["latency"] <= spec["latency_tolerance_seconds"] and delta["nodes"] == delta["prompt_bytes"] == 0:
        return {"verdict": "prune", "reason": "Deletion reduced metered tokens", "deltas": delta}
    return {"verdict": "inconclusive", "reason": "No reproducible deletion witness", "deltas": delta}


def _deletion_verdict(candidate: dict, deletion: dict, spec: dict) -> dict:
    if "error" in deletion or "error" in candidate:
        return {"verdict": "inconclusive", "reason": deletion.get("error") or candidate.get("error")}
    lost = sorted(set(deletion["failed"]) - set(candidate["failed"]))
    required = sorted(set(deletion["required_failures"]) - set(candidate["required_failures"]))
    comparison = workflow_verdict(candidate["metrics"], deletion["metrics"], spec)
    delta = comparison[2]
    if lost or required:
        return {"verdict": "keep", "witnesses": sorted(set(lost + required)), "deltas": delta}
    if candidate["failed"]:
        return {"verdict": "inconclusive", "reason": "Full candidate failed paired controls", "deltas": delta}
    return _deletion_cost_verdict(candidate, deletion, spec, comparison)


def assess_ablation(spec: dict, arms: dict, units: list[dict]) -> dict:
    """Grade trusted readback. A deletion needs a measured witness to survive."""
    missing = {"error": "Missing replay arm"}
    baseline, candidate = arms.get("baseline", missing), arms.get("candidate", missing)
    decisions = [{"selector": selector, **_deletion_verdict(candidate, arms.get(f"deletion-{i}", missing), spec)}
                 for i, selector in enumerate(units)]
    promote, reason, delta = False, "Incomplete paired replay", {}
    if "metrics" in baseline and "metrics" in candidate:
        promote, reason, delta = workflow_verdict(baseline["metrics"], candidate["metrics"], spec)
        if promote and timing_only(baseline["metrics"], candidate["metrics"], spec) and not _confirmed_timing(baseline, candidate, spec):
            promote, reason = False, "Inconclusive latency-only comparison"
        if baseline["required_failures"] or candidate["failed"]:
            promote, reason = False, "Required outputs or paired candidate answers failed"
    for decision in decisions:
        if decision["verdict"] != "keep":
            promote, reason = False, "Deletion verdict: " + decision["verdict"]
            break
    expected = {"baseline", "candidate", *(f"deletion-{i}" for i in range(len(units)))}
    complete = arms.keys() == expected and all("error" not in arm for arm in arms.values())
    return {"eligible": promote and complete, "complete": complete, "reason": reason, "deltas": delta,
            "arms": arms, "units": decisions}


def _read_trial_arm(path, arm, spec, limits, deletion):
    from ergora.definitions import workflows
    from ergora.improvement import retrospectives

    checked = workflows.inspect_manifest(path, material=True)
    if checked["digest"] != arm["manifest_sha256"] or checked["manifest"]["root"] != arm["root"]:
        raise ValueError("Archived manifest differs from its pinned arm")
    if deletion is not None:
        candidate, unit = deletion
        with tempfile.TemporaryDirectory() as temp:
            expected = retrospectives.observer_candidate(None, candidate, Path(temp) / "assets", unit["patch"], spec)
            if checked["digest"] != expected["digest"]:
                raise ValueError("Deletion manifest differs from the exact single-unit edit")
    measured = _paired_arm(path.parent / "replay", arm, checked, spec, limits)
    if "repeat_sha256" in arm:
        measured["repeat"] = _paired_arm(path.parent / "repeat", arm, checked, spec, limits)
    return measured


def ablation_report(suite: Path, archive: Path, archive_sha256: str) -> dict:
    """Reconstruct the inventory and grade the operator-pinned archive offline."""
    from ergora.definitions import workflows
    from ergora.improvement import retrospectives

    raw = read_raw(archive, 1_048_576)
    if hashlib.sha256(raw).hexdigest() != archive_sha256:
        raise ValueError("Ablation archive SHA-256 mismatch")
    index = parse_json(raw.decode(), "Ablation archive", finite=True, bounded=True)
    suite_sha, spec = workflow_suite(suite, index["suite_sha256"])
    if (suite_sha != index["suite_sha256"] or "pairs" not in spec or index["evaluator_sha256"] != spec["evaluator_sha256"]
            or index["format"] != "workflow-ablation" or index["model_revision"] != spec["model_revision"]):
        raise ValueError("Archive differs from the paired suite or deployment")
    limits = index["limits"]
    if (not 0 < limits["max_prompt_bytes"] <= spec.get("max_prompt_bytes", 16_384)
            or limits["max_leaf_tokens"] != spec["max_leaf_tokens"] or limits["endpoint"] != spec["replay_endpoint"]):
        raise ValueError("Ablation limits differ from the frozen suite")
    directory = archive.absolute().parent
    candidate = check_input_path(directory / "candidate" / "manifest", directory)
    baseline = check_input_path(directory / "baseline" / "manifest", directory)
    units = retrospectives.ablation_units(candidate, spec, baseline=baseline)
    selectors = [unit["selector"] for unit in units]
    labels = ["baseline", "candidate", *(f"deletion-{i}" for i in range(len(units)))]
    checked = workflows.inspect_manifest(baseline)
    original = checked["manifest"]
    source = index["source"]
    if (original["root"]["id"] != spec["workflow"]
            or (source is not None and (source["snapshot"] != original["root"]["digest"]
                                        or source["manifest_sha256"] != checked["digest"]))):
        raise ValueError("Baseline differs from the trial workflow or reserved snapshot")
    if (selectors != index["units"] or not isinstance(index["arms"], dict) or index["arms"].keys() - set(labels)
            or original["grant"] != workflows.inspect_manifest(candidate)["manifest"]["grant"]):
        raise ValueError("Archive differs from the candidate inventory or original grant")
    arms = {}
    for label, unit in zip(labels, [None, None, *units], strict=True):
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
            "source": source, "receipts": index["arms"]}


def workflow_verdict(baseline: dict, candidate: dict, spec: dict) -> tuple[bool, str, dict]:
    delta = {k: v - baseline[k] for k, v in candidate.items()}
    if not all(math.isfinite(v) for v in delta.values()):
        raise ValueError("Nonfinite replay delta")
    tolerance = spec["latency_tolerance_seconds"]
    if delta["cost"] > 0 or delta["latency"] > tolerance or delta["score"] < -spec["score_tolerance"]:
        return False, "End-to-end quality, cost or latency regressed", delta
    if delta["score"] > spec["score_tolerance"]:
        return True, "Strict end-to-end quality gain", delta
    if order := spec.get("simplicity_order", ["nodes", "prompt_bytes", "latency"] if "pairs" in spec else None):
        for field in order:
            if abs(delta[field]) > (tolerance if field == "latency" else 0):
                return delta[field] < 0, f"Suite-defined simplicity order decided on {field}", delta
    if delta["prompt_bytes"] <= 0 and delta["nodes"] <= 0 and (
            delta["prompt_bytes"] < 0 or delta["nodes"] < 0 or delta["latency"] < -tolerance):
        return True, "Equivalent quality with strictly simpler execution", delta
    return False, "No unambiguous end-to-end simplicity gain", delta
