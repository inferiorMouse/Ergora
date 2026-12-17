"""Frozen benchmark inputs, paired measurements and receipt-backed round decisions.

The operator selects an ordinary job request in loop.benchmark and enumerates
the allowed candidate digests. Local jobs copy the driver argument (argv[0] by
default) into a private working directory and check driver_sha256. Set
driver_arg to 1 for an interpreter followed by a script. Kubernetes jobs pin
the container image digest. Each invocation receives one final JSON argument.

The driver echoes that argument as parameters. A measured trial reports
quality_passed, window_sha256 and [baseline, candidate] scoring pairs. The
metric is the arithmetic mean of the candidate column in the granted unit.
baseline_relative_tolerance bounds drift of the paired baseline mean from
the seed round and defaults to zero. A diagnostic occupies an ordinary slot.
Its source digest pins both physical operands and their applicability.
"""

from __future__ import annotations

import hashlib
import math
import random
import re
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path

from ergora.agents.tools import job_tool
from ergora.autopilot.policy import trial_custody
from ergora.autopilot.policy.experiment_cards import validate_ceiling
from ergora.autopilot.policy.paired import _digest, _name, _paired_score, _positive
from ergora.autopilot.policy.paired import measured_workspace_gain as measured_workspace_gain
from ergora.autopilot.policy.trial_custody import is_promotion_eligible_measurement as is_promotion_eligible_measurement
from ergora.definitions import graph_contracts
from ergora.evidence.workspace import evidence_exclusion
from ergora.storage.assets import canonical_json_bytes, canonical_sha256, decode_record, read_raw

_TRIAL_KEYS = {"experiment-planner": ["candidate"], "reviewer": ["candidate", "metrics"]}
_TRIAL_KEYS_HEADING = b"Use these exact response keys when the Job parameters specify trial mode."

_LIMIT = 16_384
# The existing local provider owns the process tree. Copy the selected driver
# into a private working directory before executing the frozen argument vector.
_LOCAL_DRIVER = """import hashlib, pathlib, shutil, subprocess, sys, tempfile
position, digest, *command = sys.argv[1:]
index = int(position)
source = pathlib.Path(command[index])
with tempfile.TemporaryDirectory() as scratch:
    driver = pathlib.Path(scratch, source.name)
    shutil.copyfile(source, driver)
    with driver.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise SystemExit("Benchmark driver changed")
    shutil.copymode(source, driver)
    command[index] = str(driver)
    code = subprocess.call(command, cwd=scratch)
raise SystemExit(code)
"""


def slots(leaves, rule, *, declared=None):
    return graph_contracts.resolve_benchmark_roles(leaves, rule, declared=declared)


def run_slots(run):
    return slots(run["leaves"], run["config"]["loop"], declared=(run.get("admission") or {}).get("benchmark_roles"))


def measurement_producers(run, path):
    """Only the bound decision leaves need additional transitive evidence."""
    if "benchmark" not in run.get("config", {}).get("loop", {}):
        return ()
    job, planner, reviewer = run_slots(run)
    if path == reviewer["path"]:
        return job, planner
    return (job,) if path == planner["path"] else ()


def upstream_paths(run, leaf):
    paths = list(leaf.get("depends_on", ()))
    for producer in measurement_producers(run, leaf["path"]):
        if producer["path"] not in paths:
            paths.append(producer["path"])
    return paths


def validate_grant(rule):
    grant = rule["benchmark"]
    fields = {"capability", "request", "seed", "candidates", "baseline", "workload", "oracle", "unit", "constraints"}
    if (not isinstance(grant, dict) or not fields <= grant.keys() <= fields | {"diagnostic", "driver_sha256", "driver_arg", "baseline_relative_tolerance", "min_relative_improvement", "parity_oracle_sha256", "parity_verifier", "comparison_ref"}
            or len(canonical_json_bytes(grant)) > _LIMIT
            or not _positive(rule["target"]) or not _name(rule["metric"]) or not _name(grant["unit"])):
        raise ValueError("Invalid benchmark grant or metric")
    tolerance = grant.get("baseline_relative_tolerance", 0)
    if type(tolerance) not in (int, float) or not 0 <= tolerance < 1:
        raise ValueError("Benchmark baseline relative tolerance must be in [0, 1)")
    candidates = grant["candidates"]
    constraints = grant["constraints"]
    if (not isinstance(candidates, list) or not 1 <= len(candidates) <= 64
            or not all(_digest(c) for c in candidates) or len(set(candidates)) != len(candidates)
            or grant["seed"] not in candidates or not all(_digest(grant[k]) for k in ("baseline", "workload", "oracle"))
            or not isinstance(constraints, dict) or not constraints
            or not all(_name(k) and isinstance(v, str) and 0 < len(v) <= 256 for k, v in constraints.items())):
        raise ValueError("Benchmark requires pinned candidates, workload, baseline, oracle and constraints")
    req = grant["request"]
    if not isinstance(req, dict) or not isinstance(req.get("command"), list):
        raise ValueError("Benchmark requires an operator-selected literal job request")
    if job_tool.is_blackbox(req) and not _strict(grant):
        raise ValueError("A black-box benchmark requires a pre-run strict scoring grant")
    if req.get("authority") == "exploratory":
        raise ValueError("Official benchmark scoring requires official Job authority")
    threshold = grant.get("min_relative_improvement", 0)
    if type(threshold) not in (int, float) or not 0 <= threshold < 1:
        raise ValueError("Benchmark min_relative_improvement must be a finite fraction in [0, 1)")
    if "parity_oracle_sha256" in grant and not _digest(grant["parity_oracle_sha256"]):
        raise ValueError("Invalid frozen parity oracle digest")
    if "comparison_ref" in grant and (not _strict(grant) or not _digest(grant["comparison_ref"])):
        raise ValueError("A comparison reference requires a strict grant and a pinned digest")
    if "parity_verifier" in grant:
        verifier = grant["parity_verifier"]
        if ("parity_oracle_sha256" not in grant or not isinstance(verifier, dict)
                or verifier.keys() != {"cases_sha256", "tolerances", "outputs"} or not _digest(verifier["cases_sha256"])
                or not _errors(verifier["tolerances"]) or not isinstance(verifier["outputs"], dict)
                or verifier["outputs"].keys() - set(grant["candidates"])):
            raise ValueError("Invalid independent parity verifier grant")
        for selected in verifier["outputs"].values():
            if (not isinstance(selected, dict) or selected.keys() != {"operation_id", "name", "sha256"}
                    or not isinstance(selected["operation_id"], str) or not re.fullmatch("[a-f0-9]{32}", selected["operation_id"])
                    or not isinstance(selected["name"], str) or not selected["name"] or not _digest(selected["sha256"])):
                raise ValueError("Invalid independent parity output selection")
    if grant["capability"] == "job.local":
        if _strict(grant) and not _digest(req.get("executable_sha256")):
            raise ValueError("Strict local scoring requires a pinned executable")
        cmd = req["command"]
        index = grant.get("driver_arg", 0)
        if (not _digest(grant.get("driver_sha256")) or type(index) is not int or not 0 <= index < len(cmd)
                or not all(isinstance(arg, str) and Path(arg).is_absolute() for arg in (cmd[0], cmd[index]))):
            raise ValueError("Local benchmark requires absolute executable and digest-pinned driver paths")
    elif (grant["capability"] != "job.k8s" or not isinstance(req.get("image"), str)
          or not re.search(r"@sha256:[a-f0-9]{64}$", req["image"]) or req.get("backoff_limit", 0) != 0):
        raise ValueError("Benchmark requires job.local or a digest-pinned Kubernetes image with zero retries")
    if "diagnostic" in grant:
        _validate_diagnostic(grant["diagnostic"], rule["comparison"], constraints)


def _validate_diagnostic(diag, comparison, constraints):
    prefix = "Invalid bounded benchmark diagnostic: "
    model = "serial_floor" if comparison == "at_most" else "throughput_cap"
    if not isinstance(diag, dict):
        raise ValueError(prefix + "diagnostic must be an object")
    if diag.get("model") not in (model, "live_capacity"):
        raise ValueError(prefix + f"diagnostic.model must be {model} or live_capacity")
    if not _digest(diag.get("source")):
        raise ValueError(prefix + "diagnostic.source must be a lowercase 64-hex SHA-256 digest")
    if not _name(diag.get("constraint")) or diag["constraint"] not in constraints:
        raise ValueError(prefix + "diagnostic.constraint must name a granted constraint")
    timeout = diag.get("timeout_seconds")
    if type(timeout) is not int or not 180 <= timeout <= 300:
        raise ValueError(prefix + "diagnostic.timeout_seconds must be an integer from 180 to 300 inclusive")
    if diag.keys() - {"model", "source", "constraint", "timeout_seconds"}:
        raise ValueError(prefix + "unexpected diagnostic keys")


def read_round(directory, run, number):
    path = directory / "benchmark" / f"round-{number}.json"
    doc = decode_record(read_raw(path, 65_536))
    snapshot = run if number == run["round"] else run["round_history"][number - 1]
    if (doc.get("run_id") != run["run_id"] or doc.get("round") != number
            or canonical_sha256(doc) != snapshot.get("benchmark_sha256")):
        raise ValueError("Benchmark verdict differs from the committed round")
    return doc


def seed_reference(rule, seed):
    return {"reference_baseline": seed["reference_baseline"], "window_sha256": seed["window_sha256"],
            "baseline_relative_tolerance": rule["benchmark"].get("baseline_relative_tolerance", 0),
            "seed_receipt": seed["receipt"]}


def _strict(grant):
    return "min_relative_improvement" in grant or "parity_oracle_sha256" in grant


def _errors(values):
    return (isinstance(values, dict) and bool(values) and all(isinstance(k, str) and k and type(v) in (float, int)
            and 0 <= v < math.inf for k, v in values.items()))


def paired_bootstrap(pairs, direction: str, comparison_ref: str, min_relative_improvement: float) -> dict:
    """Sum both columns with fsum. The binary64 lower bound must strictly exceed the frozen threshold."""
    if (direction not in ("at_least", "at_most") or not _digest(comparison_ref)
            or type(min_relative_improvement) not in (float, int) or not 0 <= min_relative_improvement < 1
            or not isinstance(pairs, list | tuple) or not 8 <= len(pairs) <= 128
            or any(not isinstance(p, list | tuple) or len(p) != 2 or not all(_positive(v) for v in p) for p in pairs)):
        raise ValueError("Strict timing requires 8 to 128 positive paired blocks, a comparator, direction and threshold")
    digest = canonical_sha256(pairs)
    rng = random.Random(int(digest, 16))
    sign = 1 if direction == "at_least" else -1
    n = len(pairs)

    def effect(sample):
        ref = math.fsum(p[0] for p in sample)
        candidate = math.fsum(p[1] for p in sample)
        relative = sign * (candidate - ref) / ref
        if not math.isfinite(relative):
            raise ValueError("Strict timing produced a non-finite relative effect")
        return relative

    effects = sorted(effect([pairs[int(rng.random() * n)] for _ in range(n)]) for _ in range(4096))
    return {"method": "paired_bootstrap_percentile_95_v1", "pair_digest": digest, "sample_count": n,
            "point_effect": effect(pairs), "ci_low": effects[102], "ci_high": effects[3993], "direction": direction,
            "comparison_ref": comparison_ref, "min_relative_improvement": min_relative_improvement}


def data_argument(rule, previous):
    grant = rule["benchmark"]
    if previous and not previous["next_candidate"]:
        raise ValueError("The original benchmark grant has no confirmed successor")
    candidate = previous["next_candidate"] if previous else grant["seed"]
    diagnostic = bool(previous and previous["next_diagnostic"])
    if diagnostic:
        candidate = previous["current_best"]["candidate"]
    if candidate not in grant["candidates"]:
        raise ValueError("Candidate differs from the benchmark grant")
    argument = {k: grant[k] for k in ("baseline", "workload", "oracle", "constraints", "unit")}
    if _strict(grant):
        incumbent = previous["current_best"]["candidate"] if previous and previous["current_best"] else grant["baseline"]
        # An optional pre-run pin qualifies the initial challenger. A promoted
        # incumbent supplies its own committed identity to every later round.
        ref = grant.get("comparison_ref", incumbent) if previous and incumbent == grant["seed"] else incumbent
        argument.update(comparison_ref=ref,
                        timing="unprofiled_interleaved_blocks", min_relative_improvement=grant.get("min_relative_improvement", .01))
        if "parity_oracle_sha256" in grant:
            argument["parity_oracle_sha256"] = grant["parity_oracle_sha256"]
    return {**argument, "candidate": candidate, "metric": rule["metric"], "target": rule["target"],
            "mode": "diagnostic" if diagnostic else "trial",
            **({"diagnostic": grant["diagnostic"]} if diagnostic else {})}


def effective_binding(binding, rule, argument):
    grant = rule["benchmark"]
    req = binding["request"]
    if req != grant["request"] or binding["capability"] != grant["capability"]:
        raise ValueError("Benchmark request differs from the frozen operator selection")
    cmd = req["command"]
    changes: dict = {}
    if _strict(grant):
        changes.update(kind="blackbox_node/v1", authority=req.get("authority", "official"))
        if binding["capability"] == "job.local":
            changes.update(driver_arg=grant.get("driver_arg", 0), driver_sha256=grant["driver_sha256"])
    elif binding["capability"] == "job.local":
        cmd = [sys.executable, "-I", "-B", "-c", _LOCAL_DRIVER, str(grant.get("driver_arg", 0)), grant["driver_sha256"], *cmd]
    changes["command"] = [*cmd, canonical_json_bytes(argument).decode()]
    if argument["mode"] == "diagnostic":
        changes["timeout_seconds"] = grant["diagnostic"]["timeout_seconds"]
    request = {**req, **changes}
    return {**binding, "request": request, "input_sha256": canonical_sha256(request),
            "intent": {**binding["intent"], **changes}}


def measurement(record, result):
    """Read exactly one original output stream, including its provider identity."""
    intent = record["binding"]["intent"]
    handle, artifacts = result["handle"], result["artifacts"]
    observation = result["observation"]
    if (handle.get("run_id") != record["operation_id"] or handle.get("job_id") != "job" or not handle.get("uid")
            or handle.get("runner") != intent["provider"] or observation.get("state") != "succeeded"):
        raise ValueError("Benchmark lacks its original successful job observation")
    if intent["provider"] == "local":
        if observation.get("returncode") != 0:
            raise ValueError("Local benchmark driver did not exit successfully")
        name = "stdout.txt"
    else:
        logs = [name for name in artifacts if name.startswith("logs/")]
        if (handle.get("namespace") != intent["namespace"] or handle.get("context") != intent["context"]
                or len(logs) != 1 or not {"pods.json", "job.json"} <= artifacts.keys()):
            raise ValueError("Benchmark requires one log from the original Kubernetes Job")
        name, = logs
    stream = artifacts.get(name, {})
    text = stream.get("text")
    if not isinstance(text, str) or len(text) > _LIMIT:
        raise ValueError("Benchmark output must be bounded UTF-8 JSON")
    raw = text.encode()
    digest = hashlib.sha256(raw).hexdigest()
    if len(raw) > _LIMIT or len(raw) != stream.get("bytes") or digest != stream.get("sha256"):
        raise ValueError("Benchmark raw stream differs from its immutable receipt")
    payload = decode_record(raw)
    if canonical_sha256(payload.get("parameters")) != canonical_sha256(record["parameters"]):
        raise ValueError("Effective parameters differ from the frozen benchmark selection")
    evidence = {}
    if job_tool.is_blackbox(intent) or "authority" in result:
        identity = job_tool.blackbox_identity(record)
        if (result.get("kind") != "blackbox_node/v1" or result.get("authority") != intent.get("authority", "official")
                or result.get("attempt_sha256") != canonical_sha256(identity)):
            raise ValueError("Benchmark lacks its host-bound Job authority")
        evidence = {"authority": result["authority"], "attempt_sha256": result["attempt_sha256"],
                    "measurement_mode": record["parameters"]["mode"], "parity_evidence": record.get("parity_evidence")}
    return {**evidence, "trial": payload, "receipt": digest, "job": handle["uid"], "stream": name,
            "operation_id": record["operation_id"], "job_output_sha256": canonical_sha256(result)}


def _trial(observed):
    trial = observed["trial"]
    disposition = trial.get("disposition")
    if type(trial.get("quality_passed")) is not bool:
        raise ValueError("Benchmark lacks its quality oracle result")
    if trial["parameters"]["mode"] == "diagnostic":
        if disposition == "diagnostic" and trial["quality_passed"]:
            return None
        if disposition == "diagnostic":
            raise ValueError("Benchmark diagnostic failed its quality oracle")
    if disposition in ("oom", "rejected"):
        diagnostic = trial.get("child_diagnostic")
        if (not isinstance(diagnostic, str) or not diagnostic.strip() or len(diagnostic) > 1024
                or hashlib.sha256(diagnostic.encode()).hexdigest() != trial.get("diagnostic_sha256")
                or trial["quality_passed"] or type(trial.get("child_exit")) is not int
                or (disposition == "oom" and trial["child_exit"] == 0)
                or not _name(trial.get("wall"))):
            raise ValueError("Classified benchmark failure lacks child or diagnostic evidence")
        return None
    if disposition != "measured" or trial["quality_passed"] is not True:
        raise ValueError("Unclassified benchmark outcome or missing quality result")
    return _paired_score(trial)


def review_measurement_sha256(trial: dict) -> str | None:
    measurement = trial.get("measurement")
    return canonical_sha256(measurement) if isinstance(measurement, dict) else None


def verifier_observations(stdout: bytes, candidate: str, comparator: str | None, *,
                          admitted_contract: dict | None = None, host_receipt: dict | None = None,
                          verifier_sha256: str | None = None) -> dict:
    """Authenticate a verifier's observation against host-only shot bindings, never its own assertions.

    The pinned local program produces a complete receipt. For remote collection
    it may instead echo the canonical digest of the independently sealed receipt.
    """
    unverified = {"producer_kind": "unverified_observation", "is_promotion_eligible_measurement": False}
    try:
        output = decode_record(stdout)
    except ValueError:
        return {**unverified, "evidence_incomplete": True}
    excluded = evidence_exclusion(output)
    if excluded or not isinstance(admitted_contract, dict):
        return {**unverified, **excluded}
    try:
        observed = trial_custody.validate_measurement_receipt(host_receipt if host_receipt is not None else output)
        digest = canonical_sha256(observed)
    except (ValueError, RecursionError):
        return {**unverified, "evidence_incomplete": True}
    producer = observed["producer_kind"]
    bindings = admitted_contract.get("authenticated_receipts", {})
    if (not _digest(verifier_sha256) or admitted_contract.get("verifier_sha256") != verifier_sha256
            or not isinstance(bindings, dict) or observed["candidate_commit"] != candidate
            or observed["comparator_commit"] != comparator):
        return {**unverified, "evidence_incomplete": True}
    if host_receipt is not None:
        if (producer != "host_collector_verified"
                or (output != {"measurement_ref": digest} and canonical_sha256(output) != digest)):
            return {**unverified, "evidence_incomplete": True}
    elif producer != "pinned_local_verifier" or admitted_contract.get("producer_kind") != producer:
        return {**unverified, "evidence_incomplete": True}
    op_id = observed["op_id"]
    if producer == "pinned_local_verifier" and op_id not in bindings:
        # Only the host calls this branch after pin, sandbox and teardown verification.
        bindings = {**bindings, op_id: digest}
    bound = {**admitted_contract, "authenticated_receipts": bindings}
    if not trial_custody.authenticated_measurement(observed, admitted_contract=bound):
        return {**unverified, "evidence_incomplete": True}
    eligible = is_promotion_eligible_measurement(observed, admitted_contract=bound)
    return {
        "producer_kind": producer, "measurement_ref": digest, "contract_sha256": observed["contract_sha256"],
        "op_id": op_id, "ordinal": observed["ordinal"], "request_sha256": observed["request_sha256"],
        "package_sha256": observed["package_sha256"],
        "measurement_status": observed["status"], "is_promotion_eligible_measurement": eligible,
        **trial_custody.measurement_exclusions(observed, admitted_contract=bound),
        **({"measured_gain": True} if eligible else {}),
    }


def candidates_sha256(grant):
    return canonical_sha256(sorted(grant["candidates"]))


def diagnostic_card_verification(rule, best, observed, proposal):
    """Bind the normalized proposal to the original diagnostic without granting approval."""
    grant = rule["benchmark"]
    proof = observed["trial"].get("bound")
    provenance = proof.get("provenance") if isinstance(proof, dict) else None
    candidates = candidates_sha256(grant)
    receipt = observed["receipt"]
    bottleneck = proposal.get("physical_bottleneck") if isinstance(proposal, dict) else None
    check = {"proposed_ceiling_sha256": None, "diagnostic_stdout_sha256": receipt, "candidates_sha256": candidates,
             "physical_bottleneck_evidence_matches": isinstance(bottleneck, dict) and bottleneck.get("evidence") == receipt,
             "candidates_sha256_verified": isinstance(provenance, dict) and provenance.get("candidates_sha256") == candidates,
             "card_validation_error": None}
    card = None
    try:
        card = validate_ceiling(proposal)
        check["proposed_ceiling_sha256"] = canonical_sha256(card)
        _validate_card_evidence(rule, best, proof, card, check)
    except ValueError as error:
        check["card_validation_error"] = str(error)
    return card, check


def _validate_card_evidence(rule, best, proof, card, check):
    grant = rule["benchmark"]
    diagnostic = grant["diagnostic"]
    if not check["physical_bottleneck_evidence_matches"]:
        raise ValueError("physical_bottleneck.evidence must match diagnostic_stdout_sha256")
    if card["current_best"] != best:
        raise ValueError("current_best must match the committed incumbent")
    if not card["relaxations"]:
        raise ValueError("A ceiling requires at least one relaxation")
    for relaxation in card["relaxations"]:
        if relaxation["constraint"] not in grant["constraints"]:
            raise ValueError("Relaxation constraint must be in the frozen grant")
        if relaxation["source"] not in (check["diagnostic_stdout_sha256"], diagnostic["source"]):
            raise ValueError("Relaxation source must match the diagnostic stdout or granted physical source")
    if not isinstance(proof, dict):
        raise ValueError("Diagnostic output lacks a physical bound")
    for field, expected in (("source", diagnostic["source"]), ("model", diagnostic["model"]),
                            ("scope", "all_candidates"), ("overlap", "single_resource")):
        if proof.get(field) != expected:
            raise ValueError(f"Diagnostic bound.{field} must match {expected}")
    if not check["candidates_sha256_verified"]:
        raise ValueError("Diagnostic provenance.candidates_sha256 must match the frozen candidate set")
    value, unit = _physical_bound(rule, best, proof)
    expected = {"observed_bound": value, "unit": unit, "model": diagnostic["model"], "evidence": check["diagnostic_stdout_sha256"]}
    if card["physical_bottleneck"] != expected:
        raise ValueError("physical_bottleneck must match the verified bound value, unit and model")


def _physical_bound(rule, best, proof):
    grant = rule["benchmark"]
    diagnostic = grant["diagnostic"]
    model = diagnostic["model"]
    provenance = proof.get("provenance")
    if canonical_sha256(provenance) != diagnostic["source"]:
        raise ValueError("Diagnostic provenance digest differs from the granted source")
    for field, expected in (("constraint", diagnostic["constraint"]), ("model", model), ("workload", grant["workload"]),
                            ("constraints", grant["constraints"]), ("unit", grant["unit"]), ("scope", "all_candidates"),
                            ("overlap", "single_resource")):
        if provenance.get(field) != expected:
            raise ValueError(f"Diagnostic provenance.{field} differs from the granted physical bound")
    if not isinstance(provenance.get("assumptions"), str) or not provenance["assumptions"].strip():
        raise ValueError("Diagnostic provenance lacks physical assumptions")
    lower, upper = (("required_live_bytes_at_target", "available_bytes") if model == "live_capacity"
                    else ("unavoidable_work", "maximum_rate"))
    for field in (lower, upper):
        if not _positive(proof.get(field)) or proof[field] != provenance.get(field):
            raise ValueError(f"Diagnostic bound.{field} requires a positive operand matching its provenance")
    if model == "live_capacity":
        if provenance.get("target") != rule["target"]:
            raise ValueError("Diagnostic provenance.target differs from the granted target")
        minimum, maximum = proof[lower], proof[upper]
        if not all(type(v) is int and _positive(v) for v in (minimum, maximum)) or minimum <= maximum:
            raise ValueError("Live capacity requires integer byte counts with required bytes exceeding available bytes")
        value, unit = maximum, "bytes"
    else:
        work, rate = proof[lower], proof[upper]
        value = work / rate if model == "serial_floor" else rate / work
        unit = grant["unit"]
        reachable = value <= rule["target"] if model == "serial_floor" else value >= rule["target"]
        if reachable or (best["value"] < value if model == "serial_floor" else best["value"] > value):
            raise ValueError("Physical bound must exclude the target and allow the incumbent")
    return value, unit


def _review_ceiling_error(review, check):
    if "ceiling_sha256" not in review:
        return "Reviewer ceiling_sha256 is missing"
    if review.get("ceiling_sha256") != check["proposed_ceiling_sha256"]:
        return "Reviewer ceiling_sha256 differs from the normalized proposed card digest"
    if review.get("evidence") != check["diagnostic_stdout_sha256"]:
        return "Reviewer evidence must match diagnostic_stdout_sha256"
    if review.get("verdict") != "ceiling-reached":
        return "Reviewer verdict must be ceiling-reached to certify the proposed card"
    return None


def trial_response_contract(role):
    return _TRIAL_KEYS_HEADING + b"\n" + canonical_json_bytes({"trial_response_keys": _TRIAL_KEYS[role]})


def trial_key_error(task, role, response):
    # Apply the key restriction issued with this leaf's original input.
    lines = task.rstrip().rsplit(b"\n", 2)
    if len(lines) < 2 or lines[-2] != _TRIAL_KEYS_HEADING:
        return None
    keys = decode_record(lines[-1]).get("trial_response_keys")
    if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
        raise ValueError("Invalid trial response key declaration")
    required = set(keys)
    # The scorer classifies a missing review metric and records its falsification.
    if role == "review":
        required.discard("metrics")
    if required <= response.keys() <= set(keys):
        return None
    return f"Invalid benchmark {role} keys (expected {', '.join(keys)})"


def design_error(design, candidates):
    keys = design.keys()
    if not keys or keys - {"candidate", "ceiling_reached"}:
        return "Invalid benchmark design keys (expected candidate, ceiling_reached, or both)"
    if "candidate" in design and (not _digest(design["candidate"]) or design["candidate"] not in candidates):
        return "Design successor must be a granted candidate SHA-256"
    return None


def _selection_error(design, review, candidates):
    # The committed decision depends on a ceiling claim only in diagnostic mode.
    if error := design_error(design, candidates):
        return error
    allowed = {"candidate", "metrics", "ceiling_sha256", "verdict", "evidence"}
    if review.keys() - allowed:
        return "Unexpected benchmark review keys"
    if ("candidate" in design) != ("candidate" in review) or design.get("candidate") != review.get("candidate"):
        return "Review successor must match the candidate selected by design"
    return None


@dataclass(frozen=True)
class RoundReview:
    design: dict
    review: dict
    approved: bool
    design_task: bytes = b""
    review_task: bytes = b""

    def assess(self, rule, observed, incumbent, score, comparable):
        trial = observed["trial"]
        diagnostic = trial["parameters"]["mode"] == "diagnostic"
        error = _selection_error(self.design, self.review, rule["benchmark"]["candidates"])
        if not diagnostic and not error:
            error = (trial_key_error(self.design_task, "design", self.design)
                     or trial_key_error(self.review_task, "review", self.review))
        card = None
        ceiling_error = None
        if diagnostic and "ceiling_reached" in self.design:
            card, check = diagnostic_card_verification(rule, incumbent, observed, self.design["ceiling_reached"])
            ceiling_error = check["card_validation_error"] or _review_ceiling_error(self.review, check)
        if error or not self.approved:
            reason = error or "Measurement reviewer did not approve the round"
            return "review_rejected", f"{reason}. {ceiling_error}" if ceiling_error else reason, None
        metrics = self.review.get("metrics")
        matched = (isinstance(metrics, dict) and (metrics == {} if score is None else
                   _positive(metrics.get(rule["metric"])) and metrics[rule["metric"]] == score))
        can_certify = matched and trial["quality_passed"] and (score is None or comparable)
        if (diagnostic and can_certify and self.review.get("verdict") == "ceiling-reached"
                and self.design.get("ceiling_reached") and card is None):
            raise ValueError(ceiling_error)
        if ceiling_error or not can_certify:
            card = None
        if "candidate" not in self.design and card is None:
            return "review_rejected", ceiling_error or "A diagnostic without a verified ceiling requires a confirmed successor", None
        if not matched:
            return "metric_mismatch", None, None
        return None, ceiling_error, card


def _baseline_comparison(rule, trial, previous, score):
    baseline = statistics.mean(pair[0] for pair in trial["paired_samples"]) if score is not None else None
    reference = previous["reference_baseline"] if previous else baseline
    tolerance = rule["benchmark"].get("baseline_relative_tolerance", 0)
    comparable = baseline is not None and reference is not None and abs(baseline - reference) <= tolerance * reference
    return baseline, reference, comparable


def _parity_matches(grant, params, observed):
    if "parity_oracle_sha256" not in grant:
        return True
    verifier = grant.get("parity_verifier", {})
    selected = verifier.get("outputs", {}).get(params["candidate"])
    evidence = observed.get("parity_evidence")
    if (not selected or not isinstance(evidence, dict) or evidence.get("operation_id") != selected["operation_id"]
            or evidence["operation_id"] == observed["operation_id"] or evidence.get("authority") != "official"
            or evidence.get("sha256") != selected["sha256"] or observed["trial"].get("parity_receipt_sha256") != selected["sha256"]):
        return False
    receipt = evidence["receipt"]
    expected = {"candidate": params["candidate"], "baseline": params["baseline"], "workload": params["workload"],
                "oracle_sha256": grant["parity_oracle_sha256"], "cases_sha256": verifier["cases_sha256"],
                "tolerances": verifier["tolerances"]}
    errors = receipt.get("observed_errors")
    return (receipt.get("passed") is True and all(receipt.get(k) == v for k, v in expected.items())
            and _errors(errors) and errors.keys() == verifier["tolerances"].keys()
            and all(v <= verifier["tolerances"][k] for k, v in errors.items()))


def _strict_comparison(rule, params, observed, old):
    # The approved timing driver attests to acquisition order, block IDs and profiling state.
    trial = observed["trial"]
    if not _parity_matches(rule["benchmark"], params, observed):
        return "parity_failed", None
    if (observed.get("measurement_mode") != "trial" or trial.get("profiled") is not False
            or trial.get("interleaved") is not True):
        return "insufficient_evidence", None
    ref = params["comparison_ref"]
    if ref != (old["candidate"] if old else params["baseline"]):
        return "comparison_mismatch", None
    baseline = trial["paired_samples"]
    pairs = baseline if ref == params["baseline"] else trial.get("comparison_pairs")
    ids = trial.get("block_ids")
    if (not isinstance(pairs, list) or not 1 <= len(pairs) == len(baseline) <= 128
            or not isinstance(ids, list) or len(ids) != len(pairs)
            or not all(type(i) in (str, int) and i != "" for i in ids) or len(set(ids)) != len(ids)
            or any(not isinstance(p, list) or len(p) != 2 or not all(_positive(v) for v in p)
                   or p[1] != b[1] for p, b in zip(pairs, baseline, strict=True))):
        return "insufficient_evidence", None
    if len(pairs) < 8:
        return "insufficient_evidence", {"method": "paired_bootstrap_percentile_95_v1", "pair_digest": canonical_sha256(pairs),
                "sample_count": len(pairs), "direction": rule["comparison"], "comparison_ref": ref,
                "min_relative_improvement": params["min_relative_improvement"], "point_effect": None, "ci_low": None, "ci_high": None}
    ci = paired_bootstrap(pairs, rule["comparison"], ref, params["min_relative_improvement"])
    return ("seed" if not old else "improved" if params["candidate"] != ref and ci["ci_low"] > params["min_relative_improvement"]
            else "no_material_improvement"), ci


def verdict(rule, number, previous, observed, responses: RoundReview):
    trial = observed["trial"]
    params = data_argument(rule, previous)
    if trial.get("parameters") != params:
        raise ValueError("Benchmark measurement differs from the committed candidate")
    strict = _strict(rule["benchmark"])
    ineligible = None
    if observed.get("authority") == "exploratory":
        ineligible = "exploratory_rejected"
    elif strict and (observed.get("authority") != "official" or not _digest(observed.get("attempt_sha256"))):
        ineligible = "unbound_job"
    elif previous and trial.get("window_sha256") and previous.get("window_sha256") not in (None, trial["window_sha256"]):
        if not strict:
            raise ValueError("Benchmark scoring window changed")
        ineligible = "window_mismatch"
    elif strict and trial.get("disposition") == "measured":
        if trial.get("quality_passed") is not True:
            ineligible = "quality_failed"
        elif not isinstance(trial.get("paired_samples"), list) or not 1 <= len(trial["paired_samples"]) <= 128:
            ineligible = "insufficient_evidence"
    score = None if ineligible else _trial(observed)
    baseline, reference, comparable = _baseline_comparison(rule, trial, previous, score)
    old = previous["current_best"] if previous else None
    diagnostic = params["mode"] == "diagnostic"
    rejection, error, card = (ineligible, None, None) if ineligible else responses.assess(rule, observed, old, score, comparable)
    trusted = rejection is None
    direction = 1 if rule["comparison"] == "at_least" else -1
    gain = None
    best = old
    reason = trial["disposition"]
    ci = None
    if rejection:
        reason = rejection
    elif score is not None and not comparable:
        reason = "baseline_drift"
    elif strict and score is not None and not diagnostic:
        reason, ci = _strict_comparison(rule, params, observed, old)
        if ci and old:
            gain = ci["point_effect"]
        if reason in ("seed", "improved"):
            best = {"candidate": params["candidate"], "value": score, "unit": params["unit"], "receipt": observed["receipt"]}
    elif score is not None and not diagnostic:
        if old:
            gain = direction * (score - old["value"]) / old["value"]
        if not old or (gain is not None and gain > 0):
            best = {"candidate": params["candidate"], "value": score, "unit": params["unit"], "receipt": observed["receipt"]}
            reason = "improved" if old else "seed"
        else:
            reason = "tie" if gain == 0 else "regression"
    if diagnostic and trusted and responses.design.get("ceiling_reached") and not card:
        reason = "unverified_ceiling"
    gap = direction * (rule["target"] - best["value"]) / rule["target"] if best else 0
    slow = bool(gain is not None and gain < .01 and gap > .1)
    wall = trial["wall"] if trusted and reason == "oom" and not diagnostic else None
    stall = bool(previous and ((slow and previous["slow"]) or (wall and wall == previous["wall"])))
    rows = []
    cards = []
    if reason == "metric_mismatch" or (trusted and reason in {"tie", "regression", "oom", "rejected"}):
        condition = ("Reviewed metric disagrees with the original scoring samples" if reason == "metric_mismatch"
                     else "Trial fails quality or fails to improve the incumbent")
        observation = {rule["metric"]: score} if score is not None else {"scored_windows": 0}
        if "child_exit" in trial and score is None:
            observation = {"child_exit": trial["child_exit"]}
        card_id = f"trial-{number}"
        cards.append({"id": card_id, "baseline_ref": old["candidate"] if old else params["baseline"],
                      "candidate_delta": params["candidate"], "resource_budget": {"seconds": params.get("diagnostic", rule["benchmark"]["request"])["timeout_seconds"]},
                      "falsification_condition": condition, "status": reason})
        rows.append({"card_id": card_id, "observed_metric": observation, "window": observed["receipt"], "stop_reason": reason,
                     "hardware_bound": trial.get("wall", "unavailable")})
    window = trial.get("window_sha256") or (previous or {}).get("window_sha256")
    if ineligible:
        window = (previous or {}).get("window_sha256")
    strict_fields = {"paired_bootstrap": ci, "authority": observed.get("authority"),
                     "comparison_ref": params.get("comparison_ref"), "min_relative_improvement": params.get("min_relative_improvement"),
                     "parity_receipt_sha256": (observed.get("parity_evidence") or {}).get("sha256")} if strict else {}
    return {**strict_fields, "current_best": best, "reason": reason, "value": score, "receipt": observed["receipt"], "job": observed["job"],
            "operation_id": observed["operation_id"], "stream": observed["stream"], "job_output_sha256": observed["job_output_sha256"],
            "window_sha256": window,
            "reference_baseline": reference, "baseline": baseline, "slow": slow, "wall": wall, "stall": stall, "decision_card": card,
            "next_candidate": responses.design["candidate"] if trusted and not card else None,
            "experiment_cards": cards, "falsified_constraints": rows, **({"review_error": error} if error else {})}
