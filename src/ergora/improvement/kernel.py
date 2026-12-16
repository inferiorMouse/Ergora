"""ForgeKernel campaigns remain native; Ergora records project ownership and evidence."""

import hashlib
import json
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable
from pathlib import Path

from ergora._paths import DATA_ROOT
from ergora.configuration import bindings as layer_bindings
from ergora.configuration import catalog as components
from ergora.runtime.process import processes
from ergora.storage.assets import parse_json, read_regular_bytes
from ergora.storage.git import offline_git_command
from ergora.storage.state import State, file_lock, now

FORGE_COMMIT = components.COMPONENTS["forgekernel"]["installation"]["commit"]
_NATIVE_RESULT_LIMIT = 8_388_608


def _source_identity(checkout: Path, deadline: float | None = None,
                     stop_requested: Callable[[], bool] | None = None) -> tuple[str, bool]:
    """Check the package and the scripts used by its agent, timeout and policy paths."""
    def git(*args: str) -> bytes:
        command, env = offline_git_command(checkout, *args)
        if deadline is not None or stop_requested is not None:
            with tempfile.TemporaryDirectory(prefix="ergora-kernel-source-") as scratch:
                output = Path(scratch) / "git"
                result = processes.run(command, Path(scratch), output, 5, env=env, deadline=deadline,
                                       stop_requested=stop_requested)
                if result["status"] == "cancelled":
                    raise KeyboardInterrupt
                if result["status"] == "timed_out":
                    raise TimeoutError("Kernel source verification timed out")
                if result["status"] != "succeeded":
                    raise ValueError("Cannot verify the configured ForgeKernel checkout")
                return read_regular_bytes(output / "stdout.txt", max_bytes=_NATIVE_RESULT_LIMIT)
        try:
            return subprocess.check_output(command, env=env, stderr=subprocess.DEVNULL, timeout=5)
        except subprocess.TimeoutExpired as error:
            raise TimeoutError("Kernel source verification timed out") from error
        except subprocess.CalledProcessError as error:
            raise ValueError("Cannot verify the configured ForgeKernel checkout") from error

    return git("rev-parse", "HEAD").decode("utf-8").strip(), not git(
        "status", "--porcelain", "--untracked-files=all", "--", "src/forgekernel", "scripts"
    )


def validate_binding(binding: dict) -> None:
    layer_bindings.validate_kernel_binding(binding)


def available(binding: dict) -> dict:
    if binding["tool"] == "manual":
        return {"installed": True, "version": "not_applicable"}
    if sys.platform != "linux":
        return {"installed": False, "version": "unsupported_platform", "reason": "ForgeKernel requires Linux; use WSL2"}
    try:
        checkout = Path(binding["checkout"]).expanduser().resolve(strict=True)
        commit, clean = _source_identity(checkout)
        result = subprocess.run([str(Path(binding["python"]).expanduser()), "-c",
            "from forgekernel.paths import repo_root;print(repo_root())"], capture_output=True, text=True, timeout=5, encoding="utf-8")
        installed = result.returncode == 0 and Path(result.stdout.strip()).resolve() == checkout
        return {"installed": installed, "version": "pinned" if commit == FORGE_COMMIT and clean else "unsupported",
                "commit": commit, "source_clean": clean}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"installed": False, "version": "not_checked"}


def _store(state: State, project_id: str, document: dict) -> dict:
    with state.transaction() as db:
        db.execute("INSERT OR REPLACE INTO kernel_runs VALUES (?, ?, ?)", (document["id"], project_id, json.dumps(document)))
    return document


def listing(state: State, project_id: str) -> list[dict]:
    state.project(project_id)
    with state.connect() as db:
        return [json.loads(row[0]) for row in db.execute("SELECT document FROM kernel_runs WHERE project=? ORDER BY rowid DESC", (project_id,))]


def get(state: State, project_id: str, run_id: str) -> dict:
    for document in listing(state, project_id):
        if document["id"] == run_id:
            return document
    raise ValueError("Unknown kernel campaign in this project")


def _read_native_result(output: Path) -> dict:
    raw = read_regular_bytes(output / "stdout.txt", max_bytes=_NATIVE_RESULT_LIMIT)
    native = parse_json(raw.decode("utf-8"), "ForgeKernel native result", finite=True, bounded=True)
    if not isinstance(native, dict):
        raise ValueError("ForgeKernel native result must be a JSON object")
    return native


def _call(state: State, project_id: str, document: dict, action: str, timeout: float,
          reconcile_reason: str | None = None, *, graph_revision: int | None = None, stop_requested=None,
          operation_id: str | None = None, deadline: float | None = None) -> dict:
    if sys.platform != "linux":
        raise ValueError("ForgeKernel requires Linux; run this operation in WSL2")
    if not 1 <= timeout <= 86400:
        raise ValueError("Kernel timeout must be 1–86400 seconds")
    folder = state.root / "kernel" / document["id"]
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with file_lock(folder / "lock", blocking=False) as lock:
        # Reload after taking the lock; another caller may have just completed.
        document = get(state, project_id, document["id"])
        if graph_revision is not None:
            _candidate_authority(state, project_id, document, graph_revision)
            if stop_requested is not None and stop_requested():
                raise KeyboardInterrupt
        if (document.get("requires_reconciliation") or document["status"] in ("running", "outcome_unknown") or
                document.get("native", {}).get("native_record", {}).get("status") == "running"):
            document["requires_reconciliation"] = True
        binding = document["binding"]
        checkout = Path(binding["checkout"]).expanduser().resolve(strict=True)
        source, clean = _source_identity(checkout, deadline, stop_requested)
        if source != FORGE_COMMIT:
            raise ValueError(f"ForgeKernel adapter requires fixed commit {FORGE_COMMIT}")
        if not clean:
            raise ValueError("ForgeKernel package or execution scripts differ from the pinned adapter version")
        if action == "run" and not document.get("campaign"):
            raise ValueError("Prepare a campaign or reconcile it with status before running")
        if action == "run" and (document.get("requires_reconciliation") or document["status"] in ("running", "outcome_unknown") or
                                document.get("native", {}).get("native_record", {}).get("status") == "running"):
            if not isinstance(reconcile_reason, str) or not reconcile_reason.strip():
                raise ValueError("Previous native outcome is uncertain; confirm old jobs have stopped and provide a reconcile reason before continuing")
            document.setdefault("reconciliations", []).append({"reason": reconcile_reason, "at": now()})
            document["requires_reconciliation"] = False
        operation = operation_id or uuid.uuid4().hex
        request = {"action": action, "checkout": str(checkout), "task": str(Path(binding["task"]).expanduser().resolve()),
                   "campaign": document.get("campaign"), "native_root": str(folder / "native"),
                   "global_config_sha256": document.get("global_config_sha256"), "fresh_only": graph_revision is not None}
        request_path = folder / f"{operation}.json"
        request_path.write_text(json.dumps(request), encoding="utf-8", newline="\n")
        document.update(status="running", last_action=action, last_operation_id=operation, updated=now())
        _store(state, project_id, document)
        evidence: dict[str, object] = {"action": action, "operation_id": operation}
        try:
            result = processes.run([binding["python"], str(DATA_ROOT / "drivers/forge.py"), str(request_path)],
                                   checkout, folder / operation, timeout, lock_fd=lock.fileno(), stop_requested=stop_requested,
                                   deadline=deadline)
            evidence.update(result)
            with (Path(result["output"]) / "stderr.txt").open("rb") as diagnostics:
                evidence["stderr_preview"] = diagnostics.read(4096).decode("utf-8", errors="replace")
            if result["status"] == "succeeded":
                native = _read_native_result(Path(result["output"]))
                document.update(campaign=native.get("campaign"), native=native,
                                status="prepared" if action == "prepare" else "observed" if action in ("status", "plan") else "native_finished")
                if native.get("native_returncode", 0) != 0:
                    document["status"] = "native_failed"
                evidence["native"] = native
            else:
                document["status"] = "outcome_unknown" if action in ("run", "prepare") else result["status"]
                if document["status"] == "outcome_unknown":
                    document["requires_reconciliation"] = True
        except (OSError, ValueError, RecursionError) as error:
            document.update(status="outcome_unknown" if action in ("run", "prepare") else "failed", error=str(error))
            if document["status"] == "outcome_unknown":
                document["requires_reconciliation"] = True
        evidence["native_status"] = document["status"]
        document.setdefault("operations", []).append(evidence)
        document["updated"] = now()
        return _store(state, project_id, document)


def create(state: State, project_id: str, action: str = "plan", timeout: int = 30) -> dict:
    if sys.platform != "linux":
        raise ValueError("ForgeKernel requires Linux; run this operation in WSL2")
    if action not in ("plan", "prepare"):
        raise ValueError("Create supports plan or prepare")
    project = state.project(project_id)
    binding = components.resolve_binding(project, "kernel")["binding"]
    validate_binding(binding)
    if binding["tool"] != "forgekernel":
        raise ValueError("Bind the kernel layer to ForgeKernel before using native campaigns")
    document = {"schema_version": 1, "id": uuid.uuid4().hex, "project": project_id, "binding": binding,
                "project_revision": project["revision"], "started": now(), "status": "created",
                "acceptance": "candidate-only; requires independent project correctness/performance evaluation"}
    _store(state, project_id, document)
    try:
        checkout = Path(binding["checkout"]).expanduser().resolve(strict=True)
        document["global_config_sha256"] = {name: hashlib.sha256((checkout / "global_config" / name).read_bytes()).hexdigest()
                                             for name in ("models.toml", "loop.toml", "backends.toml")}
        _store(state, project_id, document)
        return _call(state, project_id, document, action, timeout)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        document.update(status="failed", error=str(error), updated=now())
        return _store(state, project_id, document)


def operate(state: State, project_id: str, run_id: str, action: str, timeout: int = 30, reconcile_reason: str | None = None) -> dict:
    if action not in ("run", "status"):
        raise ValueError("Existing campaigns support run or status")
    return _call(state, project_id, get(state, project_id, run_id), action, timeout, reconcile_reason)


def _candidate_authority(state: State, project_id: str, document: dict, revision: int) -> None:
    if sys.platform != "linux":
        raise ValueError("Kernel candidate generation requires Linux or WSL2")
    project = state.project(project_id)
    if revision != project["revision"] or revision != document["project_revision"]:
        raise ValueError("Kernel campaign and workflow require the current exact project revision")
    binding = components.resolve_binding(project, "kernel")["binding"]
    if binding != document["binding"] or binding["tool"] != "forgekernel":
        raise ValueError("Kernel campaign differs from the current configured tool")
    if (document["status"] not in ("prepared", "observed") or not document.get("campaign")
            or document.get("requires_reconciliation")
            or document.get("native", {}).get("native_record", {}).get("status") != "created"
            or any(entry["action"] == "run" for entry in document.get("operations", ()))):
        raise ValueError("Select a fresh prepared kernel campaign and inspect uncertain work by its original ID")


def candidate_request(state: State, project_id: str, revision: int, request: object) -> dict:
    if not isinstance(request, dict) or request.keys() != {"campaign_id"} or not isinstance(request["campaign_id"], str):
        raise ValueError("Kernel candidate generation requires an original prepared campaign_id")
    document = get(state, project_id, request["campaign_id"])
    _candidate_authority(state, project_id, document, revision)
    return {"tool": document["binding"]["tool"], "campaign_id": document["id"]}


def run_candidate(state: State, identity: dict, timeout: float, stop_requested, *, deadline: float) -> dict:
    document = get(state, identity["project"], identity["intent"]["campaign_id"])
    return _call(state, identity["project"], document, "run", timeout, graph_revision=identity["project_revision"],
                 stop_requested=stop_requested, operation_id=identity["operation_id"], deadline=deadline)


def candidate_output(state: State, run: dict) -> dict:
    if run["status"] != "native_finished":
        raise ValueError(f"Kernel campaign {run['id']} ended with {run['status']}; inspect that campaign")
    native = run["native"]
    directory = (state.root / "kernel" / run["id"] / "native").resolve()
    candidates = [(name, artifact) for name, artifact in native.get("artifacts", {}).items()
                  if name in ("best/kernel.py", "best/kernel.cu")]
    if len(candidates) != 1:
        raise ValueError("Kernel campaign must publish one original kernel candidate")
    name, artifact = candidates[0]
    if not isinstance(artifact, dict) or set(artifact) != {"path", "sha256"} or not isinstance(artifact["path"], str):
        raise ValueError("Invalid original kernel candidate receipt")
    file = Path(artifact["path"])
    campaign = Path(run["campaign"]).resolve()
    if not campaign.is_relative_to(directory) or file.is_symlink() or file.resolve() != campaign / name:
        raise ValueError("Kernel candidate escaped its original campaign")
    with file.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != artifact["sha256"]:
            raise ValueError("Kernel candidate bytes differ from the original receipt")
    return {"campaign_id": run["id"], "candidate": artifact, "acceptance": "candidate-only"}


def observe_candidate(state: State, identity: dict, request: object) -> dict:
    project_id, revision = identity["project"], identity["project_revision"]
    intent, operation_id = identity["intent"], identity["operation_id"]
    if (intent.keys() != {"tool", "campaign_id"} or intent["tool"] != "forgekernel"
            or not isinstance(intent["campaign_id"], str) or request != {"campaign_id": intent["campaign_id"]}):
        raise ValueError("Invalid saved kernel campaign selection")
    original = get(state, project_id, intent["campaign_id"])
    if original["project_revision"] != revision or original["binding"]["tool"] != intent["tool"]:
        raise ValueError("Kernel run differs from its original workflow authorization")
    match = next((entry for entry in original.get("operations", ())
                  if entry.get("operation_id") == operation_id and entry["action"] == "run"), None)
    if match is None:
        if original.get("last_operation_id") == operation_id and original["last_action"] == "run":
            return {"native_status": "outcome_unknown"}
        return {"native_status": "unconfirmed"}
    status = match["native_status"]
    observation = {"native_status": status}
    if status == "native_finished":
        try:
            observation["result"] = candidate_output(state, {**original, "status": status, "native": match["native"],
                                                             "campaign": match["native"]["campaign"]})
        except (OSError, ValueError) as error:
            observation["candidate_evidence"] = {"status": "unavailable", "reason": str(error)}
    return observation
