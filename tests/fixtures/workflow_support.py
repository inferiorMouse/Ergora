"""Shared workflow definition and handoff evidence test helpers."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

import ergora.definitions.agents as agent_definitions
import ergora.definitions.workflows as workflows
from ergora.storage.state import State

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
READ = {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []}
LIMITS = {"depth": 8, "instances": 128, "concurrency": 4, "material_bytes": 262144}


def ref(document: dict, kind: str) -> dict:
    return {
        "kind": kind,
        "id": document["definition"]["id"],
        "version": document["definition"]["version"],
        "digest": document["digest"],
    }


def analysis_agent(state: State, stage: Path, role: str) -> dict:
    """Keep the mixed backend and role constraints independent of the bundled catalog."""
    source = stage / role
    source.mkdir(parents=True, exist_ok=True)
    backend = ({"tool": "codex", "model": "gpt-6.2-sol", "reasoning_effort": "high"}
               if role == "performance-analyst" else
               {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"})
    text = b"Trace the supplied workload."
    (source / "instructions.md").write_bytes(text)
    doc = {"schema_version": 1, "id": "test-" + role, "version": "1.0.0", "description": "Trace training",
           "roles": [role], "specialties": ["analysis"], "backend": backend, "invocation_minimum": backend,
           "resources": [{"id": "method", "kind": "instructions", "path": "instructions.md",
                          "sha256": hashlib.sha256(text).hexdigest()}]}
    (source / "agent.json").write_text(json.dumps(doc))
    return ref(agent_definitions.import_bundle(state, source), "agent")


def trial_control_agents(state: State) -> tuple[dict, dict, dict]:
    """Pair a test planner with the shipped executor and reviewer for custom workflows."""
    writer, reviewer = workflows.install_preset(state, "training-optimization-loop")["agents"]
    with TemporaryDirectory(dir=state.root) as stage:
        planner = analysis_agent(state, Path(stage), "experiment-planner")
    return planner, writer, reviewer


def install_trial_control(state: State, stage: Path) -> dict:
    planner, writer, reviewer = trial_control_agents(state)
    permissions = {**READ, "write": ["workspace"], "shell": True}
    control = definition("optimization-control", [
        {**leaf("plan", planner), "role": "experiment-planner"},
        {**leaf("execute", writer), "role": "implementer", "permissions": permissions, "depends_on": ["plan"]},
        {**leaf("review", reviewer), "review_requirement": "required", "depends_on": ["execute"]},
    ])
    control.update(permissions=permissions, trial_roles={"planner": "root/plan", "writer": "root/execute", "reviewer": "root/review"})
    return ref(workflows.import_bundle(state, write_bundle(stage / control["id"], control)), "workflow")


def write_bundle(path: Path, definition_doc: dict, text: str | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    if text is not None:
        (path / "instructions.md").write_bytes(text.encode("utf-8"))
        definition_doc["resources"] = [
            {
                "id": definition_doc["id"] + "-instructions",
                "kind": "instructions",
                "path": "instructions.md",
                "sha256": hashlib.sha256(text.encode()).hexdigest(),
            }
        ]
    (path / "workflow.json").write_text(json.dumps(definition_doc, indent=2) + "\n", encoding="utf-8")
    return path


def definition(identity: str, nodes: list[dict]) -> dict:
    return {
        "schema_version": 1,
        "id": identity,
        "version": "1.0.0",
        "description": "Test workflow contract",
        "resources": [],
        "permissions": deepcopy(READ),
        "limits": deepcopy(LIMITS),
        "inputs": ["task"],
        "outputs": {"result": {"node": nodes[-1]["id"], "output": "result"}},
        "nodes": deepcopy(nodes),
    }


def leaf(identity: str, agent: dict) -> dict:
    return {
        "id": identity,
        "ref": agent,
        "role": "reviewer",
        "depends_on": [],
        "inputs": {"task": {"input": "task"}},
        "permissions": deepcopy(READ),
    }


def child(identity: str, workflow: dict) -> dict:
    return {"id": identity, "ref": workflow, "depends_on": [], "inputs": {"task": {"input": "task"}}}


def grant(**limits) -> dict:
    return {"schema_version": 1, "permissions": deepcopy(READ), "limits": {**LIMITS, **limits}}


def install_report_with_nested_review(state: State, stage: Path) -> str:
    def preset(name):
        root = workflows.install_preset(state, name)["root"]
        return workflows.get(state, root["id"], root["version"])["definition"]

    review = preset("engineering-review")
    reviewer = next(node for node in review["nodes"] if node["id"] == "architecture")
    nested = definition("nested-review", [reviewer])
    nested["response_contract"] = review["response_contract"]
    reference = ref(workflows.import_bundle(state, write_bundle(stage / "nested", nested)), "workflow")
    report = preset("evidence-report")
    parent = definition("reviewed-report", [child("review", reference), *report["nodes"]])
    parent["response_contract"] = report["response_contract"]
    workflows.import_bundle(state, write_bundle(stage / "parent", parent))
    return parent["id"]


def make_base(tmp_path: Path) -> tuple[State, dict, Path]:
    state = State(tmp_path / "state")
    agent = agent_definitions.import_bundle(state, EXAMPLES / "agents/architecture-reviewer")
    return state, ref(agent, "agent"), tmp_path


def imported(base: tuple[State, dict, Path], document: dict, text: str | None = None) -> dict:
    state, _, directory = base
    source = write_bundle(directory / (document["id"] + "-" + document["version"]), document, text)
    return workflows.import_bundle(state, source)


def readonly_proposal_manifest(state: State, directory: Path) -> Path:
    agent = agent_definitions.import_bundle(state, EXAMPLES / "agents/validation-implementer")
    proposer = {**leaf("propose", ref(agent, "agent")), "role": "implementer"}
    workflow = definition("local-proposal", [proposer])
    source = write_bundle(
        directory.parent / "proposal-workflow", workflow, "Review the complete frozen request before proposing a change.\n"
    )
    workflows.import_bundle(state, source)
    manifest = workflows.prepare_manifest(state.root, workflow["id"], workflow["version"], grant(), directory)
    return Path(manifest["path"])


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def sha(value) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def execution_receipts(subject_sha256, input_digest, pairs):
    """Independent host job inventory. Grader labels are deliberately absent from the pin."""
    out = {}
    for pair in pairs:
        record = {
            "subject_sha256": subject_sha256, "input_digest": input_digest,
            "execution_id": pair["execution_id"], "hardware": pair["hardware"],
            "workload": pair["workload"], "baseline": pair["baseline"],
            "candidate": pair["candidate"],
        }
        if "parity_entrypoint_sha256" in pair:
            record["parity_entrypoint_sha256"] = pair["parity_entrypoint_sha256"]
        if "timed_entrypoint_sha256" in pair:
            record["timed_entrypoint_sha256"] = pair["timed_entrypoint_sha256"]
        out[pair["execution_id"]] = sha(record)
    return out


def make_evidence() -> tuple[dict, bytes]:
    binary = b"\x00\xff\x80\nportable bytes"
    digest = hashlib.sha256(binary).hexdigest()
    request = {"task_id": "task-one", "goal": "复查材料"}
    profile = {"limits": {"max_parallel_units": 2}}
    spec = {"request": request, "profile": profile, "request_sha256": sha(request), "profile_sha256": sha(profile)}
    receipt = {
        "schema_version": 1,
        "job_id": "job-one",
        "job_sha256": "b" * 64,
        "state": "SUCCEEDED",
        "actor": {"id": "reviewer", "session_id": "session-one", "role": "verifier", "kind": "ci"},
        "candidate_sha": "a" * 40,
        "artifacts": [
            {"name": "record", "path": "task-one/result.bin", "sha256": digest},
            {"name": "same-bytes", "path": "task-one/copy.bin", "sha256": digest},
        ],
        "checks": [{"id": "check-one", "status": "pass", "artifact": "record"}],
    }
    outcome = {
        "status": "REVIEW_READY",
        "task_id": "task-one",
        "request_sha256": spec["request_sha256"],
        "candidate_sha": "a" * 40,
        "verification": deepcopy(receipt),
    }
    index = {
        "schema_version": 1,
        "project": "demo",
        "task_id": "task-one",
        "workflow_id": "dev-task/task-one",
        "run_id": "original-run",
        "read_only": True,
        "terminal": True,
        "temporal_status": "COMPLETED",
        "lease_released_by_operation": False,
        "execution_success": None,
        "published_evidence": "verified",
        "unresolved_jobs": [],
        "unexpected_jobs": [],
        "request_sha256": spec["request_sha256"],
        "profile_sha256": spec["profile_sha256"],
        "history_jobs_sha256": sha([{"job_id": "job-one", "job_sha256": "b" * 64}]),
        "contract": {
            "spec": spec,
            "spec_sha256": sha(spec),
            "creation_sha256": "c" * 64,
            "submission_sha256": "d" * 64,
            "agent_bindings": {"reviewer": "codex"},
            "agent_bindings_sha256": sha({"reviewer": "codex"}),
        },
        "original_outcome": outcome,
        "original_outcome_sha256": sha(outcome),
        "jobs": [
            {
                "job_id": "job-one",
                "job_sha256": "b" * 64,
                "stage": "verify",
                "request_state": "matches",
                "receipt_state": "SUCCEEDED",
                "receipt_sha256": sha(receipt),
                "receipt": receipt,
                "history_event_ids": [2, 9],
                "outcome_reference_state": "matches",
            }
        ],
        "usage": {"cost": {"state": "not_recorded", "value": None}},
    }
    return index, binary


def text_evidence(evidence: tuple[dict, bytes], texts: Sequence[str | bytes]) -> tuple[dict, dict[str, bytes]]:
    index, _ = evidence
    original = index["jobs"][0]
    blobs: dict[str, bytes] = {}
    for number, text in enumerate(texts, 1):
        raw = text if isinstance(text, bytes) else text.encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        blobs[digest] = raw
        job = deepcopy(original)
        job.update(job_id=f"job-{number}", job_sha256=str(number) * 64, outcome_reference_state="not_recorded")
        job["receipt"].update(
            job_id=job["job_id"],
            job_sha256=job["job_sha256"],
            state="FAILED",
            artifacts=[{"name": "record", "path": f"task-one/{number}.txt", "sha256": digest}],
        )
        job["receipt"]["checks"] = [{"id": "check-one", "status": "fail", "artifact": "record"}]
        job.update(receipt_state="FAILED", receipt_sha256=sha(job["receipt"]))
        if number == 1:
            index["jobs"] = []
        index["jobs"].append(job)
    index.update(temporal_status="FAILED", original_outcome=None, original_outcome_sha256=None)
    index["history_jobs_sha256"] = sha(
        [{"job_id": job["job_id"], "job_sha256": job["job_sha256"]} for job in index["jobs"]]
    )
    return index, blobs


def assemble_ablation_archive(
    state: State,
    baseline: Path,
    candidate: Path,
    suite: Path,
    directory: Path,
    replay,
    budget,
    limits: dict,
    *,
    tool_attempts: dict | None = None,
    suite_sha256: str | None = None,
    source: dict | None = None,
    simplified: Path | None = None,
) -> dict:
    """Test-only helper to assemble a pinned paired replay archive for offline ablation grading."""
    import shutil
    from itertools import combinations

    from ergora.definitions import bundles
    from ergora.improvement import evaluation, retrospectives, template_forge_eval
    from ergora.storage.assets import check_input_path, read_raw, write_immutable_record

    suite_sha, spec = evaluation.workflow_suite(suite, suite_sha256)
    oracle_sha = template_forge_eval.workload_oracle_sha256()
    limits = evaluation.workflow_limits(spec, limits)
    inputs = {"baseline": baseline, "candidate": candidate}
    if simplified is not None:
        inputs["simplified"] = simplified
    check_input_path(directory.absolute(), directory.absolute().parent)
    directory.mkdir(mode=0o700)
    manifests = {}
    for label, path in inputs.items():
        budget.remaining()
        frozen = directory / label / "manifest"
        shutil.copytree(path, frozen, symlinks=True)
        manifests[label] = workflows.inspect_manifest(frozen, material=True, include_inventory=True)
    limits["leaf_projections"] = evaluation.trial_inputs(manifests, spec, source)
    frozen_candidate = Path(manifests["candidate"]["path"])
    candidate_policy = retrospectives.arm_projections(manifests["candidate"]["composition"], limits["leaf_projections"])
    units = retrospectives.scheduled_probes(
        Path(manifests["baseline"]["path"]), frozen_candidate, spec, simplified=simplified is not None
    )
    arms = {label: evaluation.workflow_arm_pin(checked) for label, checked in manifests.items()}
    for i, unit in enumerate(units):
        label = f"deletion-{i}"
        try:
            budget.remaining()
            with TemporaryDirectory(dir=directory) as temp:
                deletion = retrospectives.observer_candidate(
                    state,
                    frozen_candidate,
                    Path(temp) / "assets",
                    unit["patch"],
                    spec,
                    source={"leaf_projections": candidate_policy},
                )
                frozen = directory / label / "manifest"
                shutil.copytree(deletion["path"], frozen, symlinks=True)
            manifests[label] = {**deletion, "path": str(frozen)}
            arms[label] = evaluation.workflow_arm_pin(deletion)
        except (ValueError, OSError, KeyError, TypeError) as error:
            arms[label] = {"error": str(error)}

    measurements: set[tuple[str, str]] = set()
    attempts = tool_attempts or {}

    def measure(label: str, sample: str) -> dict:
        evaluation.workflow_suite(suite, suite_sha)
        result = evaluation.workflow_replay(
            Path(manifests[label]["path"]),
            spec,
            directory / label / sample,
            replay,
            budget,
            limits,
            tool_attempts=attempts,
            source_composition=manifests["baseline"]["composition"],
            source=source,
            seen_measurements=measurements,
        )
        arms[label][sample + "_sha256"] = result["ref"]
        return result

    if len(manifests) == len(arms):
        results = {}
        complete = True
        for label in manifests:
            results[label] = measure(label, "replay")
            if not results[label]["complete"]:
                complete = False
                break
        if complete:
            repeats: set[str] = set()
            for left, right in combinations(results, 2):
                if left.startswith("deletion-") or (right.startswith("deletion-") and left != "candidate"):
                    continue
                a, b = results[left], results[right]
                if not a["reason"] and not b["reason"] and evaluation.timing_only(a["metrics"], b["metrics"], spec):
                    repeats.update((left, right))
            for label in reversed(manifests):
                if label in repeats and not measure(label, "repeat")["complete"]:
                    break

    path = directory / "ablation.json"
    index = {
        "format": "workflow-ablation",
        "suite_sha256": suite_sha,
        "evaluator_sha256": spec["evaluator_sha256"],
        "source": source,
        "oracle_sha256": oracle_sha,
        "challengers": list(inputs)[1:],
        "limits": limits,
        "arms": arms,
        "units": [unit["selector"] for unit in units],
    }
    write_immutable_record(path, index)
    raw = read_raw(path, 1_048_576)
    assert bundles.parse_json(raw.decode(), "Sealed ablation index") == index
    return {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()}
