"""Choose automatic project Skills once, before sealing the run's complete manifest."""

import re
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from ergora.autopilot.attempts import _agent_receipts
from ergora.autopilot.inputs import _admission
from ergora.autopilot.prompts import _capacity
from ergora.autopilot.state import _projections
from ergora.definitions import skill_material, skills, workflows
from ergora.storage.assets import MAX_TREE_BYTES, BundleCapacityError, inventory_tree
from ergora.storage.state import State

_INDEX_LIMIT = 12
_INDEX_BYTES = 4096
_EAGER_BYTES = 16384


def validate_targets(config: dict, leaves: list[dict]) -> None:
    agents = {leaf["path"] for leaf in leaves if "capability" not in leaf}
    skill_material.validate_leaf_targets(config.get("leaf_skills", {}), agents)


_SKILL_HINT_RULES: dict[str, tuple[dict[str, str], ...]] = {
    "ergora-design-council": (
        {
            "path": "root/composition",
            "skill": "ergora-design-rfc-review",
            "reason": "Review design alternatives and interface changes",
        },
    ),
    "training-optimization-loop": (
        {
            "pattern": r"flow[- ]map|tensor lifetime|execution graph",
            "path": "root/execute",
            "skill": "ergora-training-flow-map",
            "reason": "Emit a source-bound training flow map or trace tensor lifetimes",
        },
    ),
    "evidence-report": (
        {
            "pattern": r"optimi[sz]|throughput|latency|profiling|benchmark|优化|吞吐",
            "path": "root/author",
            "skill": "ergora-optimization-report",
            "reason": "Compare optimization trials and evidence",
        },
    ),
    "engineering-review": (
        {
            "pattern": r"\brfcs?\b|design proposal|设计评审",
            "paired_path": "root/structure-and-quality",
            "path": "root/architecture",
            "skill": "ergora-design-rfc-review",
            "reason": "Review the RFC against its callers",
        },
        {
            "pattern": r"pre[ -]?train|预训练",
            "paired_path": "root/correctness-and-tests",
            "path": "root/correctness",
            "skill": "ergora-pretraining-reviewer",
            "reason": "Check pretraining updates and recovery",
        },
        {
            "pattern": r"post[ -]?train|fine[ -]?tun|\b(?:sft|rlhf|dpo|ppo|grpo|rollouts?)\b|后训练|微调",
            "paired_path": "root/correctness-and-tests",
            "path": "root/correctness",
            "skill": "ergora-posttraining-reviewer",
            "reason": "Check posttraining objectives and sampling",
        },
    ),
}


def skill_hints(preset: str | None, context: dict[str, Any], leaves: list[dict[str, Any]], selections: dict[str, Any]) -> list[dict[str, str]]:
    """Suggest relevant bundled Skills without changing the frozen selection or reviewer obligations."""
    rules = _SKILL_HINT_RULES.get(preset or "", ())
    if not rules:
        return []
    paths = {leaf["path"] for leaf in leaves}
    paired = "root/correctness-and-tests" in paths
    text = " ".join(filter(None, [
        context.get("goal"),
        context.get("task_text"),
        (context.get("task_file") or {}).get("text"),
        *context.get("review_packet", {}).get("changed_paths", []),
    ])).lower().replace("_", " ")
    hints: list[dict[str, str]] = []
    for rule in rules:
        pattern = rule.get("pattern")
        if pattern is not None and not re.search(pattern, text):
            continue
        path = rule["paired_path"] if paired and "paired_path" in rule else rule["path"]
        skill = rule["skill"]
        if path in paths and skill not in selections.get(path, ()):
            hints.append({
                "code": "leaf_skill_recommended",
                "severity": "info",
                "message": f"{rule['reason']}. Consider --leaf-skill {path}={skill}.",
            })
    return hints


def _priority(head: dict) -> tuple[int, str]:
    scope = head["applies_to"]
    return (0 if "leaves" in scope else 1 if scope else 2, head["name"])


def _matches(scope: dict, workflow: dict, node: dict) -> bool:
    values = {
        "workflows": {workflow["id"], workflow.get("preset")},
        "roles": {node["role"]},
        "leaves": {node["path"], node["path"].rsplit("/", 1)[-1], node["ref"]["id"]},
    }
    return all(values[key].intersection(options) for key, options in scope.items())


def _excluded(run: dict, leaf: dict) -> bool:
    return ("capability" in leaf or leaf.get("quarantined") is True
            or leaf["role"] in ("research", "researcher", "synthesis", "synthesizer")
            or _projections.is_narrative_blind_leaf(run["config"], leaf["path"], run=run))


def _heads(state: State, run: dict) -> list[dict]:
    if not run["config"]["project_skills"]:
        run["admission"]["diagnostics"].append({
            "code": "project_skills_disabled", "severity": "info", "message": "Automatic project Skills disabled",
        })
        return []
    reviewers = _projections.is_reviewer_only_workflow(run)
    heads = skills.versions(state, run["project"], heads_only=True)["active"]
    return sorted((h for h in heads if h["active"] and h["activation"] in ("index", "eager")
                   and (h["applies_to"] or not reviewers)), key=_priority)


@dataclass
class _Plan:
    state: State
    run: dict
    mcp: set[str]
    versions: dict[str, dict] = field(default_factory=dict)
    remaining: int = MAX_TREE_BYTES
    sources: dict[str, Path] = field(default_factory=dict)
    selection: dict[str, list[str]] = field(default_factory=dict)
    indexed: dict[str, list[str]] = field(default_factory=dict)
    accepted: dict[str, list[str]] = field(default_factory=dict)
    skipped: dict[str, set[str]] = field(default_factory=dict)
    pinned: dict[str, str] = field(default_factory=dict)

    def explicit(self) -> None:
        config = self.run["config"]
        for path, selectors in config.get("leaf_skills", {}).items():
            if _projections.is_narrative_blind_leaf(config, path, run=self.run):
                raise ValueError(f"Cannot attach leaf_skills to a blind proposer: {path}")
            self.selection[path] = list(selectors)
            for selector in selectors:
                name, digest = skills.parse_leaf_selector(selector)
                self.pinned[name] = selector
                if digest is not None:
                    self.sources[selector] = Path(self.resolve(name, digest)["path"])

    def resolve(self, name: str, digest: str) -> dict:
        selector = skills.project_selector(name, digest)
        if selector in self.versions:
            return self.versions[selector]
        version = skills.get(self.state, self.run["project"], digest)
        if version["name"] != name:
            raise ValueError(f"Project Skill name differs from selector: {selector}")
        inventory_tree(Path(version["path"]), reject_symlink_ancestors=True, max_directories=500, max_depth=32)
        self.versions[selector] = version
        return version

    def reserve_manifest(self, base: dict, trees: Path | None, owner: str | None) -> None:
        self.remaining -= workflows.manifest_bytes(self.state.root, base, owner)
        if trees:
            self.remaining -= sum(p.stat().st_size for p in trees.rglob("*") if p.is_file())

    def stage(self, staging: ExitStack, base: dict) -> tuple[Path | None, dict]:
        if not self.selection:
            return None, base
        directory = Path(staging.enter_context(TemporaryDirectory(prefix="ergora-leaf-skills-", dir=self.state.root))) / "leaf-skills"
        workflows.stage_leaf_skills(directory, self.selection, indexed_leaves=self.mcp.intersection(self.selection),
                                    project_sources=self.sources, indexed_only=self.indexed)
        root = base["root"]
        return directory, workflows.preview(self.state.root, root["id"], root["version"], base["grant"], leaf_skill_root=directory)

    def drop_last(self) -> None:
        selector, paths = self.accepted.popitem()
        name, _ = skills.parse_leaf_selector(selector)
        for path in paths:
            self.selection[path].remove(selector)
            if not self.selection[path]:
                del self.selection[path]
            if name in self.indexed.get(path, ()):
                self.indexed[path].remove(name)
                if not self.indexed[path]:
                    del self.indexed[path]
        if all(selector not in items for items in self.selection.values()):
            del self.sources[selector]
        self.skip("project_skill_budget_capped", name)

    def skip(self, code: str, name: str) -> None:
        self.skipped.setdefault(code, set()).add(name)

    def report(self) -> None:
        eager = []
        for selector, paths in self.accepted.items():
            name = self.versions[selector]["name"]
            for path in paths:
                if name not in self.indexed.get(path, ()):
                    eager.append(name)
                    self.run["config"].setdefault("leaf_skills", {}).setdefault(path, []).append(selector)
        diagnostics = self.run["admission"]["diagnostics"]
        indexed = [name for names in self.indexed.values() for name in names]
        if indexed or eager:
            counts = {"indexed": len(indexed), "eager": len(eager)}
            names = sorted(set(indexed + eager))
            diagnostics.append({"code": "project_skills_active", "severity": "info", "names": names, **counts,
                                "message": f"Project Skills ({len(indexed)} indexed, {len(eager)} eager) " + ", ".join(names)})
        messages = {
            "project_skills_require_task_mcp": "Text-only leaves skipped indexed Skills requiring Task MCP",
            "project_skill_index_capped": "Project Skill index limit reached, skipped",
            "project_skill_budget_capped": "Automatic project Skill budget reached, skipped",
            "project_skill_unavailable": "Conflicting tree pin or missing read permission, skipped",
        }
        for code, skipped in self.skipped.items():
            diagnostics.append({"code": code, "severity": "info", "names": sorted(skipped),
                                "message": messages[code] + " " + ", ".join(sorted(skipped))})


@dataclass
class _LeafBudget:
    headroom: int
    eager: int
    scopes: list[dict]
    index: int = _INDEX_BYTES

    def consume(self, size: int, *, indexed: bool) -> bool:
        if size > min(self.headroom, self.index if indexed else self.eager):
            return False
        if any(size > scope["remaining"] for scope in self.scopes):
            return False
        for scope in self.scopes:
            scope["remaining"] -= size
        self.headroom -= size
        if indexed:
            self.index -= size
        else:
            self.eager -= size
        return True


def _consider(plan: _Plan, node: dict, head: dict, budget: _LeafBudget) -> None:
    name, digest, path = head["name"], head["digest"], node["path"]
    selector = skills.project_selector(name, digest)
    indexed = head["activation"] == "index"
    if indexed and path not in plan.mcp:
        plan.skip("project_skills_require_task_mcp", name)
        return
    if (plan.pinned.get(name, selector) != selector
            or not workflows.scope_covers(skill_material.uri(name, digest), node["permissions"]["read"])):
        plan.skip("project_skill_unavailable", name)
        return
    if indexed and len(plan.indexed.get(path, ())) >= _INDEX_LIMIT:
        plan.skip("project_skill_index_capped", name)
        return
    version = plan.resolve(name, digest)
    tree = Path(version["path"])
    cost = 0 if selector in plan.sources else sum((tree / rel).stat().st_size for rel in version["files"])
    if cost > plan.remaining:
        plan.skip("project_skill_budget_capped", name)
        return
    if indexed:
        line = skill_material.catalog_line(name, digest, head["description"])
        size = skill_material.rendered_bytes({"indexed_skill": True, "text": line})
        if not budget.consume(size, indexed=True):
            plan.skip("project_skill_index_capped", name)
            return
        plan.indexed.setdefault(path, []).append(name)
    else:
        size = workflows.eager_skill_bytes(node, version, inline=path not in plan.mcp)
        if not budget.consume(size, indexed=False):
            plan.skip("project_skill_budget_capped", name)
            return
    plan.remaining -= cost
    plan.sources[selector] = tree
    plan.accepted.setdefault(selector, []).append(path)
    plan.selection.setdefault(path, []).append(selector)


def _select(plan: _Plan, base: dict, heads: list[dict]) -> None:
    run = plan.run
    _capacity.freeze_packet_diff_delivery_plan(run, base)
    nodes = {node["path"]: node for node in base["instances"]}
    scopes = {path: {"remaining": n["limits"]["material_bytes"] - n["usage"]["material_bytes"]}
              for path, n in nodes.items() if n["kind"] == "workflow"}
    material = base["grant"]["limits"]["material_bytes"]
    matches = {head["name"]: [] for head in heads}
    for leaf in run["leaves"]:
        if _excluded(run, leaf):
            continue
        path = leaf["path"]
        node = nodes[path]
        occupied = {i for item in node["resources"] for i in item["ids"]}
        occupied.update(item["skill"]["name"] for item in node["resources"] if item["kind"] == "skill")
        candidates = [h for h in heads if h["name"] not in occupied and _matches(h["applies_to"], run["workflow"], node)]
        if not candidates:
            continue
        remaining = _capacity.compute_leaf_prompt_budget(run, base, leaf)["base_headroom_bytes"]
        budget = _LeafBudget(remaining, min(_EAGER_BYTES, int(0.15 * remaining), int(0.20 * material)),
                             [s for parent, s in scopes.items() if path.startswith(parent + "/")])
        for head in candidates:
            matches[head["name"]].append((node, budget))
    # Reserve global capacity in Skill priority order, independent of leaf traversal.
    for head in heads:
        try:
            for node, budget in matches[head["name"]]:
                _consider(plan, node, head, budget)
        except BundleCapacityError:
            plan.skip("project_skill_budget_capped", head["name"])


def _freeze(plan: _Plan, preview: dict, staging: ExitStack, directory: Path, owner: str | None):
    root = preview["root"]
    trees, expected = plan.stage(staging, preview)
    heads = _heads(plan.state, plan.run)
    if heads:
        plan.reserve_manifest(expected, trees, owner)
        _select(plan, expected, heads)
    restage = bool(plan.accepted)
    while True:
        try:
            if restage:
                staging.close()
                trees, expected = plan.stage(staging, preview)
            manifest = workflows.prepare_manifest(plan.state.root, root["id"], root["version"], preview["grant"], directory,
                                                   owner_run_id=owner, leaf_skill_root=trees)
            break
        except BundleCapacityError:
            # Final serialized bindings and compiled prompts can consume the last bytes of the bundle.
            if not plan.accepted:
                raise
            plan.drop_last()
    plan.report()
    return manifest, expected


def prepare_manifest(state: State, directory: Path, run: dict, preview: dict, owner_run_id: str | None) -> dict:
    config, admission = run["config"], run["admission"]
    mcp = {leaf["path"] for leaf in run["leaves"] if "capability" not in leaf and
           _agent_receipts.effective_leaf_mode(config, leaf["path"], run=run) in ("task-mcp", "workspace-task-mcp")}
    plan = _Plan(state, run, mcp)
    plan.explicit()
    with ExitStack() as staging:
        manifest, expected = _freeze(plan, preview, staging, directory, owner_run_id)
    checked = workflows.inspect_manifest(directory, material=True, include_inventory=True)
    if (checked["manifest"]["preview_sha256"] != expected["preview_sha256"]
            or checked["digest"] != manifest["digest"]
            or checked["manifest"]["root"]["digest"] != admission["coverage"]["root_digest"]
            or checked.get("owner_run_id") != owner_run_id):
        raise ValueError("Frozen Autopilot manifest differs from the admitted preview")
    if plan.selection:
        admission["leaf_skills"] = _admission.leaf_skill_bindings(checked)
        admission["project_skill_index"] = _admission.project_skill_index(checked)
        _, mandatory, optional = _admission.skill_attachment_requirements(
            directory / "assets", checked["composition"], admission["routes"],
        )
        _admission.record_skill_attachments(admission, mandatory, optional)
    return checked
