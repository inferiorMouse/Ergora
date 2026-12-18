"""Compare delivered council facts separately from each critic's private lens and route."""

from __future__ import annotations

from pathlib import Path

from ergora.agents.attempts import run_delivery
from ergora.autopilot.attempts import _agent_receipts, _routing
from ergora.autopilot.inputs import _views
from ergora.autopilot.prompts import _task_context, _tasks
from ergora.autopilot.state import _projections
from ergora.definitions import workflows
from ergora.identity import canonical_sha256, git_oid, sha256_bytes
from ergora.improvement import lessons


def _common(run: dict, directory: Path, composition: dict, leaf: dict, task: _routing.LeafTask) -> dict:
    path = leaf["path"]
    context = run["initial_context"]
    view = context.get("repo_view") or {}
    scope = context.get("repo_scope") or {}
    oid = view.get("commit") or scope.get("commit")
    if not git_oid(oid) or (scope and oid != scope.get("commit")):
        raise ValueError("Council needs one frozen repository commit")
    prior = run["admission"]["council_round"].get("prior")
    if prior and prior["repo_oid"] != oid:
        raise ValueError("Council exchange changed repository commit")
    if not _projections.opening_council_critic(run, leaf):
        raise ValueError(f"{path} is not an independent read-only council critic")
    external, repo = _views.leaf_read_grants(directory, run, leaf, verify=True)
    if view and not repo:
        raise ValueError(f"{path} lacks the frozen council repository grant")
    grant = run_delivery.task_mcp_grant_digest(external_artifacts=external, repo_view=repo)
    items = _agent_receipts.scoped_evidence(run, path)
    expected = run["admission"]["council_round"].get("attachment_sha256")
    if expected and not any(item["sha256"] == expected and _projections.attachment_entry_visible_for_leaf(run, leaf, item)
                            for key in ("evidence_files", "spilled_evidence") for item in context.get(key, ())):
        raise ValueError(f"{path} lacks the admitted council attachment")
    skills = [{k: v for k, v in item.items() if k != "relative_path"}
              for item in composition.get("leaf_skills", {}).get(path, [])]
    node = next(n for n in composition["instances"] if n["path"] == path)
    common_resources = [(r["kind"], r["content_digest"]) for r in node["resources"]
                        if r["kind"] == "skill" or any(s["instance"] == "root" for s in r["sources"])]
    # Ignore only the generated per-leaf address. Feedback and the remainder of the
    # fitted task are shared facts too, including any compacted material.
    header = _task_context._task_bytes(_agent_receipts.task_header(run, leaf, run["round"]))
    shared = task.shared_size
    if not shared or not task.content[shared:].startswith(header):
        raise ValueError(f"{path} is missing its admitted council premise boundary")
    tail = task.content[shared + len(header):]
    if task.retry_diagnostic_sha256:
        tail = _tasks._strip_retry_diagnostic_prefix(tail, run, leaf, run["round"], None)
    actual = task.content[:shared] + tail
    return {
        "brief_sha256": sha256_bytes(actual), "repo_oid": oid, "scope": scope,
        "repo_view_sha256": view.get("sha256"), "grant_sha256": grant, "permissions": leaf["permissions"],
        "inventory": {"operator_evidence": workflows.operator_evidence_index(items),
                      "external": {uri: row["handle"]["sha256"] for uri, row in (external or {}).items()},
                      "skills": skills, "resources": common_resources},
        "neutral_cards_digest": (run["admission"].get("neutral_premise_cards") or {}).get(path),
        "compact_sources": task.compact_sources, "context_sha256": canonical_sha256(context),
    }


def freeze(run: dict, directory: Path, composition: dict) -> None:
    """Fit every opening before either critic can spend, including when concurrency is limited."""
    if "council_round" not in run["admission"]:
        return
    premises = {}
    for leaf in run["leaves"]:
        task = _tasks._fit_leaf_task(run, composition, leaf, ([], {}, None), run_dir=directory)
        premises[leaf["path"]] = _common(run, directory, composition, leaf, task)
    digests = {lessons.common_premise_digest(value) for value in premises.values()}
    if len(digests) != 1:
        raise ValueError("Council critics have different fitted premises, Skills or read grants")
    run["admission"]["common_premise_digest"] = digests.pop()
    run["admission"]["common_premise"] = next(iter(premises.values()))


def verify(run: dict, directory: Path, composition: dict, leaf: dict, task: _routing.LeafTask) -> None:
    if "council_round" not in run["admission"]:
        return
    premise = _common(run, directory, composition, leaf, task)
    if lessons.common_premise_digest(premise) != run["admission"].get("common_premise_digest"):
        raise ValueError(f"{leaf['path']} differs from the frozen council premise")
