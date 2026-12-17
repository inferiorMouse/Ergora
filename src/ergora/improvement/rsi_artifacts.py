"""Capture, authenticate and replay pinned RSI artifacts in fresh, owner-bound workspaces."""

import json
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryFile

from ergora._paths import IMPORT_ROOT
from ergora.definitions import agents, bundles, packages, skills, workflows
from ergora.identity import canonical_json_bytes, sha256_bytes
from ergora.runtime import landlock
from ergora.runtime.process import processes
from ergora.storage import assets, blobs

_MARKERS = {"agent": "agent.json", "workflow": "workflow.json", "skill": "SKILL.md"}
_OWNERS = {"workflow": workflows, "agent": agents}


def read_file(path):
    return assets.read_regular_bytes(path, max_bytes=8_388_608, reject_symlink_ancestors=True)


def _inventory(path):
    return assets.inventory_tree(path, label="RSI", max_directories=500, max_depth=32, reject_symlink_ancestors=True)


def _kind(files):
    kinds = [k for k, marker in _MARKERS.items() if marker in files]
    if len(kinds) != 1:
        raise ValueError("Expected one unambiguous workflow, agent or skill bundle")
    return kinds[0]


class _PendingBlobs:
    """Spool distinct members outside the database until the entire replay is admitted."""

    def __init__(self, stream):
        self.stream = stream
        self.entries = {}

    def add(self, raw, media_type="application/octet-stream"):
        digest = sha256_bytes(raw)
        if digest not in self.entries:
            self.stream.write(raw)
            self.entries[digest] = len(raw), media_type
        return digest

    def publish(self, state, db):
        self.stream.seek(0)
        for digest, (size, media_type) in self.entries.items():
            raw = self.stream.read(size)
            if sha256_bytes(raw) != digest:
                raise ValueError("Staged artifact changed")
            blobs.put_blob(state, raw, media_type, db=db)


def _capture(pending, path):
    if not path.is_dir():
        raw, info = assets.read_regular_with_stat(path, max_bytes=8_388_608, reject_symlink_ancestors=True)
        digest = pending.add(raw)
        name = "candidate" + path.suffix
        assets.relative_path(name)
        return {"artifact_kind": "file", "digest": digest, "bundle_meta": {},
                "files": {name: {"sha256": digest, "executable_bits": info.st_mode & 0o111}}, "directories": []}, {}
    before = _inventory(path)
    digest, files, directories = before
    bundles.check_path_spellings([*directories, *files], "RSI bundle")
    kind = _kind(files)
    if kind == "skill":
        meta = {"id": skills.metadata(path)["name"]}
        document = {}
    else:
        document = _OWNERS[kind].inspect_bundle(path, material=True)
        if document["digest"] != digest:
            raise ValueError("Bundle changed during inspection")
        meta = {k: document["definition"][k] for k in ("id", "version")}
    for name, item in files.items():
        raw = assets.read_regular_bytes(path / name, max_bytes=assets.MAX_TREE_BYTES, reject_symlink_ancestors=True)
        if pending.add(raw) != item["sha256"]:
            raise ValueError("Bundle member digest changed")
    if _inventory(path) != before:
        raise ValueError("Bundle inventory changed during capture")
    return {"artifact_kind": kind, "digest": digest, "bundle_meta": meta,
            "files": files, "directories": directories}, document


def _ref(snapshot):
    return {"kind": snapshot["artifact_kind"], "digest": snapshot["digest"], **snapshot["bundle_meta"]}


class _Closure:
    def __init__(self, state, deps, pending):
        self.pending = pending
        self.state = state
        self.sources = {}
        self.paths = {}
        self.used = set()
        for path in deps:
            snapshot, document = _capture(pending, path)
            if snapshot["artifact_kind"] not in _OWNERS or snapshot["digest"] in self.sources:
                raise ValueError("Expected distinct agent or workflow dependencies")
            self.sources[snapshot["digest"]] = snapshot, document
            self.paths[snapshot["digest"]] = str(path.absolute())

    def resolve(self, ref):
        digest = ref["digest"]
        if digest in self.sources:
            self.used.add(digest)
            snapshot, document = self.sources[digest]
        else:
            owner = _OWNERS[ref["kind"]].library(self.state.root)
            selected = owner.get(ref["id"], ref["version"])
            snapshot, document = _capture(self.pending, Path(selected["path"]))
        if _ref(snapshot) != ref:
            raise ValueError("Workflow dependency pin mismatch")
        return snapshot, document

    def dependencies(self, root):
        supplied = [(snapshot["artifact_kind"], doc) for snapshot, doc in self.sources.values()]
        refs = packages.dependency_closure(self.state.root, root, supplied)
        return [self.resolve(ref)[0] for ref in refs]

    def freeze(self, path):
        snapshot, document = _capture(self.pending, path)
        if snapshot["artifact_kind"] != "file":  # Only bundle imports need the local source path.
            self.paths[snapshot["digest"]] = str(path.absolute())
        snapshot["dependencies"] = self.dependencies(document) if snapshot["artifact_kind"] == "workflow" else []
        return snapshot, self.pending.add(canonical_json_bytes(snapshot), "application/json")


@dataclass(frozen=True)
class FrozenReplay:
    before: dict
    after: dict
    verifier: bytes
    bindings: dict


@contextmanager
def freeze(state, doc, replay):
    with TemporaryFile() as stream:
        pending = _PendingBlobs(stream)
        yield _freeze(state, doc, replay, pending), pending


def _freeze(state, doc, replay, pending):
    closure = _Closure(state, replay.deps, pending)
    before, incumbent = closure.freeze(replay.before)
    after, candidate = closure.freeze(replay.after)
    if (closure.used != closure.sources.keys() or before["artifact_kind"] != doc["artifact_kind"]
            or after["artifact_kind"] != doc["artifact_kind"] or before["digest"] != doc["incumbent_digest"]
            or before["digest"] == after["digest"] or before["bundle_meta"].get("id") != after["bundle_meta"].get("id")
            or (doc["artifact_kind"] != "file" and doc["target"]["id"] != before["bundle_meta"]["id"])):
        raise ValueError("Invalid proposal, dependency, identity or incumbent binding")
    verifier = read_file(replay.verifier)
    bindings = {"source_paths": closure.paths, "candidate_digest": after["digest"], "snapshot_blob": candidate, "bundle_meta": after["bundle_meta"],
                "incumbent_snapshot_blob": incumbent, "verifier_digest": pending.add(verifier)}
    return FrozenReplay(before, after, verifier, bindings)


def authenticate(state, doc):
    blobs.get_blob(state, doc["verifier_digest"])
    for key, digest in (("snapshot_blob", doc["candidate_digest"]), ("incumbent_snapshot_blob", doc["incumbent_digest"])):
        snapshot = json.loads(blobs.get_blob(state, doc[key]))
        if snapshot["digest"] != digest or snapshot["artifact_kind"] != doc["artifact_kind"]:
            raise ValueError("Artifact snapshot binding mismatch")
        if key == "snapshot_blob" and snapshot["bundle_meta"] != doc["bundle_meta"]:
            raise ValueError("Candidate bundle metadata changed")
        for member in [snapshot, *snapshot["dependencies"]]:
            for item in member["files"].values():
                blobs.get_blob(state, item["sha256"])


def _write(path, raw, bits=0):
    with path.open("xb") as stream:
        stream.write(raw)
    path.chmod(0o400 | bits)


def _stage(state, target, snapshot):
    target.mkdir(parents=True)
    for name in snapshot["directories"]:
        (target / assets.relative_path(name)).mkdir()
    for name, item in snapshot["files"].items():
        raw = blobs.get_blob(state, item["sha256"])
        _write(target / assets.relative_path(name), raw, item["executable_bits"])
    for name in reversed(snapshot["directories"]):
        (target / name).chmod(0o500)
    target.chmod(0o500)


def _check(path, snapshot):
    if snapshot["artifact_kind"] == "file":
        return sha256_bytes(read_file(path)) == snapshot["digest"]
    return _inventory(path) == (snapshot["digest"], snapshot["files"], snapshot["directories"])


def _stamp(path):
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_mode, info.st_ctime_ns


def _witness(staged, script, verifier):
    if read_file(script) != verifier or not all(_check(p, s) for p, s in staged):
        raise ValueError("Staged replay material changed")
    paths = [script, script.parent, script.parent / "deps"]
    for path, snapshot in staged:
        paths.append(path)
        if snapshot["artifact_kind"] != "file":
            paths.extend(path / name for name in (*snapshot["directories"], *snapshot["files"]))
    return [_stamp(p) for p in paths]


def require_confinement():
    ok, error = landlock.probe_acceptance_sandbox(min_abi=1)
    if not ok:
        raise ValueError(f"RSI verification requires Linux Landlock and seccomp-BPF isolation: {error}")


def _command(script, candidate, mode, output, *, policy_file: Path):
    argv = [sys.executable, "-I", "-B", str(script), str(candidate), mode]
    abi = landlock.probe_landlock().abi_version or 0
    policy = landlock.build_acceptance_policy(
        output, extra_readonly_paths=(script.parent, IMPORT_ROOT, *landlock.executable_readonly_roots(sys.executable)),
        min_abi=4 if abi >= 4 else 1, restrict_tcp_network=abi >= 4,
    )
    _write(policy_file, canonical_json_bytes(policy.to_dict()))
    return landlock.wrap_command(argv, policy, policy_file=policy_file, isolated_python=True,
                                 python_executable=sys.executable, seccomp_profile="acceptance")


def replay_phase(state, work, phase, frozen, timeout):
    snapshot = frozen.before if phase == "before" else frozen.after
    work.mkdir()
    script, candidate, deps, output = (work / name for name in ("verify.py", "candidate", "deps", "output"))
    _write(script, frozen.verifier)
    deps.mkdir()
    output.mkdir()
    if snapshot["artifact_kind"] == "file":
        name, item = next(iter(snapshot["files"].items()))
        candidate = work / name
        _write(candidate, blobs.get_blob(state, item["sha256"]), item["executable_bits"])
    else:
        _stage(state, candidate, snapshot)
    staged = [(candidate, snapshot)]
    for dep in snapshot["dependencies"]:
        path = deps / dep["artifact_kind"] / dep["digest"]
        _stage(state, path, dep)
        staged.append((path, dep))
    for folder in deps.iterdir():
        folder.chmod(0o500)
    deps.chmod(0o500)
    work.chmod(0o500)
    before = _witness(staged, script, frozen.verifier)
    mode = "control" if phase == "control" else "replay"
    argv = _command(script, candidate, mode, output, policy_file=work.parent / f"{phase}.landlock-policy.json")
    result = processes.run(argv, output, work.parent / (phase + "-logs"), timeout,
                           env={"ERGORA_VERIFY_DEPS_DIR": str(deps), "ERGORA_VERIFY_OUTPUT_DIR": str(output)})
    if result["status"] == "timed_out":
        raise TimeoutError("Candidate replay timed out")
    if result.get("subtree_cleanup") or result["status"] not in {"failed", "succeeded"}:
        raise ValueError("Unconfirmed replay cleanup")
    unchanged = before == _witness(staged, script, frozen.verifier)
    if phase == "before" and (work.parent / "before-logs/stderr.txt").stat().st_size:
        raise ValueError("Expected a clean baseline failure signal")
    return result["returncode"], unchanged


def _installed(state, project, ref):
    if ref["kind"] == "skill":
        present = state.read_query(lambda db: db.execute("SELECT 1 FROM skill_versions WHERE project=? AND digest=?",
                                                         (project, ref["digest"])).fetchone())
        return bool(present and skills.get(state, project, ref["digest"]))
    if ref["kind"] == "file":
        return False
    stored = _OWNERS[ref["kind"]].library(state.root).lookup(ref["id"], ref["version"])
    if stored and stored["digest"] != ref["digest"]:
        return None
    return bool(stored)


def _matches_source(source, member):
    try:
        return _inventory(Path(source)) == (member["digest"], member["files"], member["directories"])
    except (OSError, ValueError):
        return False


def _import_problem(source, member, item):
    if not source or not _matches_source(source, member):
        return "Restore the verified source before import"
    if item["kind"] == "skill" and Path(source).name != item["id"]:
        return f"Rename the verified directory to {item['id']} before import."
    return None


def activation(state, doc, *, revert=False):
    key = "incumbent_snapshot_blob" if revert else "snapshot_blob"
    snapshot = json.loads(blobs.get_blob(state, doc[key]))
    ref = _ref(snapshot)
    project = doc["project"]
    imports, unavailable = [], []
    installed = False
    for member in [*snapshot["dependencies"], snapshot]:
        item = _ref(member)
        if item["kind"] == "skill" and doc["skill_source"] != "project":
            reason = ("Embedded skill requires a parent definition revision" if doc["skill_source"] == "embedded"
                      else "Bundled skill requires a preset revision")
            unavailable.append({"ref": item, "reason": reason})
            continue
        installed = _installed(state, project, item)
        if item["kind"] == "file" or installed:
            continue
        source = doc["source_paths"].get(item["digest"])
        if installed is None:
            unavailable.append({"ref": item, "reason": "Version occupied by another digest. Publish a new version."})
        elif reason := _import_problem(source, member, item):
            unavailable.append({"ref": item, "reason": reason})
        else:
            imports.append({"kind": item["kind"], "source": source})
    guidance = {"bundle_ref": ref, "unavailable": unavailable, "installed": bool(installed),
                "imports": [] if unavailable else imports}
    if unavailable:
        guidance["next"] = unavailable[0]["reason"]
    elif ref["kind"] == "workflow":
        guidance["config"] = {"workflow": ref["id"], "workflow_version": ref["version"]}
    elif ref["kind"] == "agent":
        guidance["next"] = "Pin bundle_ref in the parent workflow and select its verified version."
    elif ref["kind"] == "skill":
        guidance["leaf_skill"] = "project:" + ref["id"] + "@" + ref["digest"]
    else:
        guidance["next"] = "Deploy through the code owner and obtain a host execution witness."
    return {"activation_performed": False, "activation": guidance}
