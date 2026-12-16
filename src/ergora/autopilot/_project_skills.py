"""Choose automatic project Skills once, before sealing the run's complete manifest."""

from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from ergora.autopilot import _admission, _agent_receipts, _capacity, _projections
from ergora.definitions import skill_material, skills, workflows
from ergora.storage.state import State

_INDEX_LIMIT = 12
_INDEX_BYTES = 4096
_EAGER_BYTES = 16384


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
            or _projections.is_blind_proposer_leaf(run["config"], leaf["path"], run=run))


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
    sources: dict[str, Path] = field(default_factory=dict)
    selection: dict[str, list[str]] = field(default_factory=dict)
    indexed: dict[str, list[str]] = field(default_factory=dict)
    eager: list[str] = field(default_factory=list)
    skipped: dict[str, set[str]] = field(default_factory=dict)
    pinned: dict[str, str] = field(default_factory=dict)

    def explicit(self) -> None:
        config = self.run["config"]
        for path, selectors in config.get("leaf_skills", {}).items():
            if _projections.is_blind_proposer_leaf(config, path, run=self.run):
                raise ValueError(f"Cannot attach leaf_skills to a blind proposer: {path}")
            self.selection[path] = list(selectors)
            for selector in selectors:
                name, digest = skills.parse_leaf_selector(selector)
                self.pinned[name] = selector
                if digest is not None:
                    self.resolve(name, digest)

    def resolve(self, name: str, digest: str) -> dict:
        selector = f"project:{name}@{digest}"
        version = skills.get(self.state, self.run["project"], digest)
        if version["name"] != name:
            raise ValueError(f"Project Skill name differs from selector: {selector}")
        self.sources[selector] = Path(version["path"])
        return version

    def stage(self, staging: ExitStack, base: dict) -> tuple[Path | None, dict]:
        if not self.selection:
            return None, base
        directory = Path(staging.enter_context(TemporaryDirectory(prefix="ergora-leaf-skills-"))) / "leaf-skills"
        workflows.stage_leaf_skills(directory, self.selection, indexed_leaves=self.mcp.intersection(self.selection),
                                    project_sources=self.sources, indexed_only=self.indexed)
        root = base["root"]
        return directory, workflows.preview(self.state.root, root["id"], root["version"], base["grant"], leaf_skill_root=directory)

    def skip(self, code: str, name: str) -> None:
        self.skipped.setdefault(code, set()).add(name)

    def report(self) -> None:
        diagnostics = self.run["admission"]["diagnostics"]
        indexed = [name for names in self.indexed.values() for name in names]
        if indexed or self.eager:
            counts = {"indexed": len(indexed), "eager": len(self.eager)}
            names = sorted(set(indexed + self.eager))
            diagnostics.append({"code": "project_skills_active", "severity": "info", "names": names, **counts,
                                "message": f"Project Skills ({len(indexed)} indexed, {len(self.eager)} eager) " + ", ".join(names)})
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
    selector = f"project:{name}@{digest}"
    indexed = head["activation"] == "index"
    if indexed and path not in plan.mcp:
        plan.skip("project_skills_require_task_mcp", name)
        return
    if (plan.pinned.get(name, selector) != selector
            or not workflows.scope_covers(skill_material.uri(name, digest), node["permissions"]["read"])):
        plan.skip("project_skill_unavailable", name)
        return
    if indexed:
        size = len(skill_material.catalog_line(name, digest, head["description"]).encode("utf-8")) + 2
        if len(plan.indexed.get(path, ())) >= _INDEX_LIMIT or not budget.consume(size, indexed=True):
            plan.skip("project_skill_index_capped", name)
            return
        if selector not in plan.sources:
            plan.resolve(name, digest)
        plan.indexed.setdefault(path, []).append(name)
    else:
        version = plan.resolve(name, digest)
        size = workflows.eager_skill_bytes(node, version, inline=path not in plan.mcp)
        if not budget.consume(size, indexed=False):
            plan.skip("project_skill_budget_capped", name)
            return
        plan.run["config"].setdefault("leaf_skills", {}).setdefault(path, []).append(selector)
        plan.eager.append(name)
    plan.selection.setdefault(path, []).append(selector)


def _select(plan: _Plan, base: dict, heads: list[dict]) -> None:
    run = plan.run
    _capacity.freeze_packet_diff_delivery_plan(run, base)
    nodes = {node["path"]: node for node in base["instances"]}
    scopes = {path: {"remaining": n["limits"]["material_bytes"] - n["usage"]["material_bytes"]}
              for path, n in nodes.items() if n["kind"] == "workflow"}
    material = base["grant"]["limits"]["material_bytes"]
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
            _consider(plan, node, head, budget)
    plan.report()


def prepare_manifest(state: State, directory: Path, run: dict, preview: dict, owner_run_id: str | None) -> dict:
    config, admission = run["config"], run["admission"]
    mcp = {leaf["path"] for leaf in run["leaves"] if "capability" not in leaf and
           _agent_receipts.effective_leaf_mode(config, leaf["path"], run=run) in ("task-mcp", "workspace-task-mcp")}
    plan = _Plan(state, run, mcp)
    plan.explicit()
    with ExitStack() as staging:
        root = preview["root"]
        trees, expected = plan.stage(staging, preview)
        if heads := _heads(state, run):
            _select(plan, expected, heads)
            if plan.eager or plan.indexed:
                trees, expected = plan.stage(staging, preview)
        manifest = workflows.prepare_manifest(state.root, root["id"], root["version"], preview["grant"], directory,
                                               owner_run_id=owner_run_id, leaf_skill_root=trees)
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
