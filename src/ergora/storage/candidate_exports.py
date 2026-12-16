"""Read original candidate publications and their immutable creation and run receipts."""

from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, Unpack

from ergora.storage.assets import canonical_sha256 as sha
from ergora.storage.assets import check_input_path, decode_record, manifest_digest, read_raw, relative_input_path
from ergora.storage.git import GitMaterials

if TYPE_CHECKING:
    from ergora.storage.state import State

_FILES = {"agent-bindings.json", "task.json", "policy.json", "binding.json", "compiled.json", "project.json", "task.spec.json"}


def original_spec(document: dict) -> dict:
    if "schema_version" not in document and "kind" not in document:
        return document
    if (document.get("kind") != "composition-task-admission" or type(document.get("schema_version")) is not int
            or document["schema_version"] != 1 or document["sha256"] != sha({k: v for k, v in document.items() if k != "sha256"})):
        raise ValueError("Original task admission identity changed")
    fields = {"schema_version", "kind", "legacy_spec", "composition", "budget", "sha256"}
    if document.keys() - {"issue_source", "context", "verification"} != fields:
        raise ValueError("Original task admission has missing or unknown fields")
    composition = document["composition"]
    manifest = composition["manifest"]
    if set(manifest) != {"files", "digest"} or not 1 <= len(manifest["files"]) <= 500:
        raise ValueError("Invalid frozen composition manifest")
    inventory = {}
    for name, item in manifest["files"].items():
        relative_input_path(name)
        if set(item) != {"executable_bits", "content_base64"} or type(item["executable_bits"]) is not int or item["executable_bits"] & ~0o111:
            raise ValueError("Invalid frozen composition file")
        raw = base64.b64decode(item["content_base64"], validate=True)
        inventory[name] = {"sha256": hashlib.sha256(raw).hexdigest(), "executable_bits": item["executable_bits"]}
    if manifest_digest(inventory) != manifest["digest"]:
        raise ValueError("Frozen composition manifest differs from its original digest")
    graph = decode_record(base64.b64decode(manifest["files"]["composition.json"]["content_base64"], validate=True))
    if graph["root"] != composition["root"] or graph["preview_sha256"] != composition["preview_sha256"]:
        raise ValueError("Frozen composition identity differs from its original graph")
    return document["legacy_spec"]


class CandidateRecords:
    def __init__(self, project: dict, home: Path, task_id: str):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", task_id):
            raise ValueError("Invalid original task ID")
        reg = project["registration"]
        if reg["status"] != "published":
            raise ValueError("A published registration is required")
        self.execution = reg["definition"]["execution"]
        self.root = Path(self.execution["state_directory"])
        config = Path(self.execution["config_directory"])
        for name, expected_file in reg["files"].items():
            if sha(decode_record(read_raw(check_input_path(config / name, config)))) != sha(expected_file):
                raise ValueError("Registered configuration drift: " + name)
        marker = reg["files"]["ergora/registrations/" + project["id"] + ".json"]
        if marker["control_home"] != str(home):
            raise ValueError("Original project belongs to another control directory")
        self.task_id = task_id
        self.workflow_id = "dev-task/" + task_id
        self.record = self.read(f"ergora/task-creations/{task_id}.intent.json", 16 * 1_048_576)
        if type(self.record.get("schema_version")) is not int or self.record["schema_version"] != 1:
            raise ValueError("Unsupported original creation intent format")
        self.files = self.record["files"]
        if (set(self.files) != _FILES or self.record["project"] != project["id"] or self.record["repo"] != project["repo"]
                or self.record["control_home"] != str(home) or self.record["execution"] != self.execution
                or self.record["registration_sha256"] != reg["sha256"] or self.record["definition"]["task_id"] != task_id):
            raise ValueError("Creation intent differs from its original registration or task")
        self.spec = original_spec(self.files["task.spec.json"])
        if (self.files["project.json"] != reg["files"]["projects/" + project["id"] + ".json"]
                or self.spec["request"]["task_id"] != task_id or self.spec != self.files["compiled.json"]["spec"]
                or self.spec["request_sha256"] != sha(self.spec["request"]) or self.spec["profile_sha256"] != sha(self.spec["profile"])):
            raise ValueError("Task inputs differ from their original project or compiled contract")
        self.created = self.read(f"ergora/task-creations/{task_id}.result.json")
        expected = {"schema_version": 1, "project": project["id"], "task_id": task_id, "intent_sha256": sha(self.record),
                    "compiled_sha256": sha(self.files["compiled.json"]),
                    "file_content_sha256": {name: sha(value) for name, value in self.files.items()}}
        if (sha(self.created) != sha(expected) or any(sha(self.read(f"tasks/{task_id}/{name}", 4 * 1_048_576)) != digest
                for name, digest in expected["file_content_sha256"].items())):
            raise ValueError("Published task files differ from their original creation receipt")

    def read(self, name: str, limit: int = 1_048_576) -> dict:
        try:
            return decode_record(read_raw(check_input_path(self.root / name, self.root), limit))
        except FileNotFoundError as error:
            raise ValueError("Original candidate record is unavailable: " + name) from error

    def _submission_records(self) -> tuple[dict | None, dict | None, dict]:
        base = f"ergora/task-submissions/{self.task_id}"

        def optional(kind):
            path = check_input_path(self.root / f"{base}.{kind}.json", self.root)
            try:
                return decode_record(read_raw(path))
            except FileNotFoundError:
                return None

        # Read the terminal entries first. A peer can publish a later checkpoint
        # while this reader is collecting the earlier immutable links.
        result, rejection, attempt, intent = (optional(name) for name in ("result", "rejection", "attempt", "intent"))
        status = {"task_id": self.task_id, "workflow_id": self.workflow_id, "run_id": None,
                  "creation_sha256": sha(self.record), "intent_sha256": None, "attempt_sha256": None,
                  "result_sha256": None, "rejection_sha256": None, "status": "not_recorded"}
        if intent is None:
            if any(value is not None for value in (result, rejection, attempt)):
                raise ValueError("Submission records have no original intent")
            return None, None, status
        expected = {key: self.record[key] for key in ("schema_version", "control_home", "project", "registration_sha256", "execution")}
        expected.update(operation="start", project_revision=intent["project_revision"], task_id=self.task_id,
                        creation_sha256=sha(self.record), spec_sha256=sha(self.files["task.spec.json"]), workflow_id=self.workflow_id)
        checkpoint = {"schema_version": 1, "intent_sha256": sha(intent), "workflow_id": self.workflow_id,
                      "spec_sha256": intent["spec_sha256"]}
        if (type(intent["project_revision"]) is not int or intent["project_revision"] < 1 or sha(intent) != sha(expected)
                or (attempt is not None and sha(attempt) != sha(checkpoint))):
            raise ValueError("Original submission intent or attempt conflicts with its creation")
        status.update(intent_sha256=sha(intent), attempt_sha256=None if attempt is None else sha(attempt),
                      status="prepared" if attempt is None else "unknown")
        if rejection is not None:
            reason, run = rejection["reason"], rejection["run_id"]
            if (result is not None or (attempt is not None) != (reason == "start_conflict")
                    or not ((reason in ("lookup_rejected", "start_conflict") and run is None)
                            or (reason in ("preexisting_run", "start_conflict") and _valid_run(run)))
                    or sha(rejection) != sha({**checkpoint, "run_id": run, "reason": reason})):
                raise ValueError("Submission rejection conflicts with its original attempt")
            status.update(status="rejected", rejection_sha256=sha(rejection))
        elif result is not None:
            run = result["run_id"]
            if attempt is None or not _valid_run(run) or sha(result) != sha({**checkpoint, "run_id": run}):
                raise ValueError("Submission result conflicts with its saved intent or dispatch checkpoint")
            status.update(status="submitted", run_id=run, result_sha256=sha(result))
        return intent, result, status

    def submission_status(self) -> dict:
        return self._submission_records()[2]

    def submission(self) -> tuple[dict, dict]:
        intent, result, _ = self._submission_records()
        if intent is None or result is None:
            raise ValueError("Candidate requires its original completed submission")
        return intent, result


def _valid_run(value) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= 128 and value.strip() == value


def creation(state: State, project_id: str, task_id: str) -> dict:
    project = state.project(project_id)
    records = CandidateRecords(project, state.root, task_id)
    return {"project": project_id, "project_revision": project["revision"], "task_id": task_id,
            "runtime_status": "not_queried", "execution_started_by_operation": False, "status": "published",
            "files": dict.fromkeys(records.files, "matches"), "result_saved": True,
            "intent_sha256": records.created["intent_sha256"], "created_revision": records.record["project_revision"],
            "compiled_sha256": records.created["compiled_sha256"], "agent_bindings": records.files["agent-bindings.json"],
            **({"amendment": records.record["definition"]["amendment"]} if "amendment" in records.record["definition"] else {})}


def show(state: State, project_id: str, task_id: str) -> dict:
    project = state.project(project_id)
    records = CandidateRecords(project, state.root, task_id)
    request = records.spec["request"]
    file_digest = {}
    for key, filename in (("spec_file_sha256", "task.spec.json"), ("agent_bindings_file_sha256", "agent-bindings.json")):
        raw = read_raw(check_input_path(records.root / "tasks" / task_id / filename, records.root), 4 * 1_048_576)
        if sha(decode_record(raw)) != sha(records.files[filename]):
            raise ValueError("Original task file changed during readback: " + filename)
        file_digest[key] = hashlib.sha256(raw).hexdigest()
    document = records.files["task.spec.json"]
    return {"project": project_id, "project_revision": project["revision"], "task_id": task_id,
            "task_type": request["task_type"], "goal": request["input"]["goal"][:200], "tracker": request["tracker"],
            "runtime_status": "not_queried", "request_sha256": records.spec["request_sha256"],
            "profile_sha256": records.spec["profile_sha256"], "spec": records.spec, "frozen_project": records.files["project.json"],
            "agent_bindings": records.files["agent-bindings.json"], **file_digest,
            **({"admission_envelope": document} if "legacy_spec" in document else {})}


def export_records(project: dict, home: Path, task_id: str) -> tuple[dict, dict]:
    repo = Path(project["repo"])
    git = GitMaterials(repo)
    if repo.resolve() != repo or git.read("rev-parse", "--show-toplevel").decode().rstrip("\n") != str(repo):
        raise ValueError("Export repository no longer has its registered canonical Git root")
    records = CandidateRecords(project, home, task_id)
    submission, submitted = records.submission()
    base = f"ergora/task-exports/{task_id}"
    intent = records.read(base + ".intent.json")
    attempt = records.read(base + ".attempt.json")
    receipt = records.read(base + ".result.json")
    target = records.read(f"tasks/{task_id}/export.json")
    branch = target["branch"]
    if (not isinstance(intent["actor_id"], str) or not intent["actor_id"].strip()
            or not isinstance(branch, str) or not 1 <= len(branch) <= 1024 or branch.startswith("-")
            or git.read("check-ref-format", "--branch", branch).decode().rstrip("\n") != branch):
        raise ValueError("Export branch or actor is invalid")
    expected = {**submission, "operation": "export", "project_revision": intent["project_revision"],
                "submission_sha256": sha(submission), "run_id": submitted["run_id"], "repo": project["repo"],
                "candidate_sha": target["candidate_sha"], "branch": target["branch"], "actor_id": intent["actor_id"]}
    if (type(intent["project_revision"]) is not int or intent["project_revision"] < 1 or sha(intent) != sha(expected)
            or target != {k: intent[k] for k in ("candidate_sha", "repo", "branch")}
            or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", target["candidate_sha"])
            or not re.fullmatch(r"[a-f0-9]{64}", attempt["outcome_sha256"])
            or sha(attempt) != sha({"schema_version": 1, "workflow_id": intent["workflow_id"], "run_id": submitted["run_id"],
                                    "intent_sha256": sha(intent), "outcome_sha256": attempt["outcome_sha256"]})
            or type(receipt["lease_released"]) is not bool or sha(receipt) != sha({**attempt, "lease_released": receipt["lease_released"]})):
        raise ValueError("Export result conflicts with its original candidate, submission or checkpoint")
    return {**target, "project": project["id"], "project_revision": project["revision"], "task_id": task_id,
            "runtime_status": "not_queried", "checked_out": False, "merged": False, "execution_success": None,
            "attempt_saved": True, "result_saved": True, "status": "exported", "workflow_id": intent["workflow_id"],
            "run_id": submitted["run_id"], "intent_sha256": sha(intent), "lease_released": receipt["lease_released"]}, receipt


def export_status(state: State, project_id: str, task_id: str) -> dict:
    return export_records(state.project(project_id), state.root, task_id)[0]


class ExportSelection(TypedDict):
    run_id: str
    candidate_sha: str
    base_branch: str


def inspect_export(state: State, project_id: str, task_id: str, **selection: Unpack[ExportSelection]) -> dict:
    from ergora.storage.state import now

    allowed = ExportSelection.__required_keys__ | ExportSelection.__optional_keys__
    if not ExportSelection.__required_keys__ <= selection.keys() <= allowed:
        raise TypeError("Export inspection requires run_id, candidate_sha and base_branch")
    candidate_sha = selection["candidate_sha"]
    base_branch = selection["base_branch"]
    project = state.project(project_id)
    exported, _ = export_records(project, state.root, task_id)
    if (exported["run_id"], exported["candidate_sha"]) != (selection["run_id"], candidate_sha):
        raise ValueError("Candidate inspection must pin the original exported run and candidate")
    repo = GitMaterials(Path(project["repo"]))
    branch = exported["branch"]
    for name in (base_branch, branch):
        if repo.read("check-ref-format", "--branch", name).decode().rstrip("\n") != name:
            raise ValueError("Invalid export branch")
    base = show(state, project_id, task_id)["spec"]["request"]["repository"]["base_sha"]
    if any(repo.read("cat-file", "-t", oid).strip() != b"commit" for oid in (base, candidate_sha)):
        raise ValueError("Candidate inspection requires the original base and candidate commits")
    refs = repo.read("for-each-ref", "--format=%(refname) %(objectname) %(symref)", "refs/heads/" + branch)
    current = None
    for row in refs.decode().splitlines():
        refname, oid, symref = row.split(" ", 2)
        if refname == "refs/heads/" + branch:
            if symref:
                raise ValueError("Export branch is symbolic")
            current = oid
    return {"export": exported, "base_sha": base, "candidate_sha": candidate_sha, "branch": branch,
            "current_branch_sha": current, "branch_matches_candidate": None if current is None else current == candidate_sha,
            "base_branch": base_branch, "objects_verified_as_commits": True, "observed_at": now(),
            "coverage": "Current local objects and one ref only; no fetch, ref write or workflow lookup"}
