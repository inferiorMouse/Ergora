"""Seal the original council proposals with their authorized common inputs and host receipts."""

from __future__ import annotations

from contextlib import suppress
from pathlib import Path

from ergora.autopilot.attempts import _receipts
from ergora.autopilot.inputs import _admission, _grants, _provenance
from ergora.autopilot.prompts import _premise, _tasks
from ergora.autopilot.state import _events, _store
from ergora.configuration.routing import model_family
from ergora.definitions import agents, workflows
from ergora.identity import canonical_json_bytes, canonical_sha256, nonblank_text, sha256_bytes
from ergora.improvement import lessons, research
from ergora.storage import assets, blobs
from ergora.storage.state import State

FILE = "design-dossier.json"


def research_evidence(result: dict) -> dict:
    """Keep source links and truncation explicit, without exporting the host's egress audit."""
    if (result.get("public_only") is not True or result.get("execution_authorized") is not False
            or result.get("source_trust") != "untrusted_external_evidence"):
        raise ValueError("Council research requires untrusted public-only evidence")
    return {k: result[k] for k in ("source_trust", "execution_authorized", "run_id", "public_only",
                                   "snapshots", "brief_items", "omitted_items", "truncated")}


def _proposal(state: State, run: dict, leaf: dict, family: str, *, native: bool) -> dict:
    path = leaf["path"]
    node = run["node_states"][path]
    receipt = {k: node[k] for k in ("last_run_id", "last_input_digest", "output_sha256", "completed_round")}
    if native:
        verified = _receipts.verify_leaf(state, run, leaf)
        receipt.update(verified.receipt)
        if model_family(receipt["model"], tool=receipt["backend"]) != family:
            raise ValueError(f"Council critic {path} used a different model family")
        attempt = _tasks.OpeningAttempt(verified.dispatch_round, node["last_run_id"],
                                        verified.supplied_input["request"].get("shared_task_bytes"))
        _tasks.verify_leaf_task_prefix(verified.task, run, leaf, attempt, [])
        document = verified.document
    else:
        if node.get("used_custom_runner") is not True:
            raise ValueError("Council runner differs from the original admission")
        document = assets.decode_record(blobs.get_blob(state, node["output_sha256"]))
    text = agents.response_text(document)
    if not nonblank_text(text):
        raise ValueError(f"Council critic {path} did not supply a proposal")
    return {"critic": path, "family": family, "origin": "agent" if native else "host_runner",
            "receipt": receipt, "proposal": text}


def _round(state: State, directory: Path, run: dict) -> dict:
    checked = workflows.inspect_manifest(directory / "manifest", material=True)
    leaves = _admission.bind_frozen_review_requirements(directory, run, complete=True, checked=checked)
    pins = _provenance.read_admitted_leaf_bindings(directory, run)
    families = _provenance.check_independent_families(run, pins, directory=directory)
    admission = run["admission"]
    premise = admission["common_premise"]
    if lessons.common_premise_digest(premise) != admission["common_premise_digest"]:
        raise ValueError("Invalid common council premise")
    completions = {e["details"]["node"]: e["details"] for e in _events._iter_events(directory)
                   if e["event"] == "leaf_completed"}
    proposals = []
    for leaf in leaves:
        path = leaf["path"]
        _receipts._verify_completion(path, run["node_states"][path], completions.get(path, {}))
        task = _tasks._fit_leaf_task(run, checked["composition"], leaf, ([], {}, None), run_dir=directory)
        _premise.verify(run, directory, checked["composition"], leaf, task)
        proposals.append(_proposal(state, run, leaf, families[path], native=admission["council_round"]["native"]))
    return {"run_id": run["run_id"], "manifest_digest": checked["digest"],
            "repo_oid": premise["repo_oid"], "common_premise_digest": admission["common_premise_digest"],
            "proposals": proposals}


def _build(state: State, run: dict, *, opening: bool = False) -> dict:
    if "council_round" not in run["admission"] or run["status"] != "completed":
        raise ValueError("A design dossier requires a completed independent council")
    directory = _store.run_dir(state, run["run_id"])
    current = _round(state, directory, run)
    meta = run["admission"]["council_round"]
    rounds, web = [], None
    if prior := meta.get("prior"):
        if opening:
            raise ValueError("A focused exchange requires a Round 1 dossier")
        previous = _original(state, run["project"], prior, opening=True)
        if previous["repo_oid"] != current["repo_oid"]:
            raise ValueError("Council exchange changed repository commit")
        rounds.extend(previous["rounds"])
        current["disputed_claims"] = meta["disputed_claims"]
        web = previous.get("research")
    elif record := meta.get("research"):
        web = research_evidence(research.replay_public_brief(state, run["project"], record["run_id"]))
        if canonical_sha256(web) != record["digest"]:
            raise ValueError("Research differs from the delivered council evidence")
    rounds.append(current)
    payload = {"kind": "design-dossier", "project": run["project"], "run_id": run["run_id"],
               "repo_oid": current["repo_oid"], "rounds": rounds, "execution_authorized": False,
               "source_trust": "untrusted_external_evidence" if web else "advisory",
               **({"research": web} if web else {})}
    return {**payload, "dossier_sha256": canonical_sha256(payload)}


def _sealed(state: State, run: dict, *, publish: bool = False, opening: bool = False) -> tuple[Path, dict]:
    document = _build(state, run, opening=opening)
    path = _store.run_dir(state, run["run_id"]) / FILE
    raw = canonical_json_bytes(document) + b"\n"
    if publish:
        with suppress(FileExistsError):
            assets.write_atomic_bytes(path, raw, mode=0o400, exclusive=True)
    if assets.read_regular_bytes(path, max_bytes=len(raw), reject_symlink_ancestors=True) != raw:
        raise ValueError("Sealed design dossier differs from the original council receipts")
    return path, document


def _original(state: State, project: str, ref: dict, *, opening: bool) -> dict:
    _, run = _store.load_run_state(state, _store.validate_run_id(ref.get("run_id", "")))
    if run["project"] != project:
        raise ValueError("Design dossier belongs to another project")
    _, original = _sealed(state, run, opening=opening)
    if original["dossier_sha256"] != ref.get("dossier_sha256"):
        raise ValueError("Design dossier digest contradicts the original council receipts")
    return original


def inspect(state: State, run: dict, *, publish: bool = False) -> dict:
    path, doc = _sealed(state, run, publish=publish)
    return {"path": str(path), "run_id": run["run_id"], "dossier_sha256": doc["dossier_sha256"],
            "web_material_used": "research" in doc, "execution_authorized": False, "source_trust": doc["source_trust"]}


def verify_import(state: State, project: str, raw: bytes, *, opening: bool = False) -> dict:
    doc = assets.decode_record(raw)
    digest = canonical_sha256({k: v for k, v in doc.items() if k != "dossier_sha256"})
    if doc.get("kind") != "design-dossier" or doc.get("project") != project or digest != doc.get("dossier_sha256"):
        raise ValueError("Invalid design dossier digest or provenance")
    original = _original(state, project, doc, opening=opening)
    if raw != canonical_json_bytes(original) + b"\n":
        raise ValueError("Design dossier bytes differ from the original seal")
    return original


def read_opening(state: State, project: str, path: Path) -> dict:
    raw = assets.read_regular_bytes(path, max_bytes=_grants.MAX_SPILLED_EVIDENCE_BYTES, reject_symlink_ancestors=True)
    return verify_import(state, project, raw, opening=True)


def _is_dossier(doc: dict) -> bool:
    return doc.get("kind") == "design-dossier" or "dossier_sha256" in doc


def _document(text: str):
    stripped = text.removeprefix("\ufeff").lstrip()
    if not stripped.startswith(("{", "[")):
        return None
    try:
        return assets.parse_json(stripped, "operator input", finite=True)
    except (RecursionError, ValueError):
        if any(key in stripped for key in ('"design-dossier"', '"dossier_sha256"', '"untrusted_external_evidence"')):
            raise ValueError("Malformed design dossier or research evidence") from None
        return None


def require_ordinary_inputs(material: object) -> None:
    """Check whole documents in the frozen input before any context file can be paged or trimmed."""
    pending = [material]
    while pending:
        item = pending.pop()
        if isinstance(item, bytes):
            item = item.decode()
        if isinstance(item, str):
            item = _document(item)
        if isinstance(item, dict):
            if _is_dossier(item) or item.get("source_trust") == "untrusted_external_evidence":
                raise ValueError("Supply external research through a sealed design dossier using --evidence-file")
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)


def import_evidence(state: State, project: str, evidence: list[dict]) -> dict | None:
    """Identify an exported dossier by content even if the operator renamed it."""
    result = None
    for item in evidence:
        text = item["text"]
        if item["name"] != FILE:
            doc = _document(text)
            if not isinstance(doc, dict) or not _is_dossier(doc):
                require_ordinary_inputs(doc)
                continue
        if result:
            raise ValueError("A writer handoff needs an unambiguous design dossier")
        raw = text.encode()
        sealed = verify_import(state, project, raw)
        result = {"dossier_sha256": sealed["dossier_sha256"], "file_sha256": sha256_bytes(raw),
                  "run_id": sealed["run_id"], "web_material_used": "research" in sealed,
                  "repo_oid": sealed["repo_oid"], "execution_authorized": False, "source_trust": sealed["source_trust"]}
    return result
