"""Optional host composition of a read-only council before ordinary two-leaf Forge."""

from __future__ import annotations

import re
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from ergora.autopilot.coordination import _dossier
from ergora.autopilot.inputs import _provenance, _snapshots, _sources
from ergora.autopilot.policy import profiles
from ergora.autopilot.policy._types import StartOptions, measure_tick
from ergora.autopilot.workspace.git import identity as worktree
from ergora.definitions import graph_contracts
from ergora.identity import canonical_sha256, nonblank_text, sha256_bytes
from ergora.improvement import research
from ergora.storage import assets
from ergora.storage.git import GitMaterials
from ergora.storage.state import State

RECOMMENDATION = "design_council_recommended"
_NEW_WORK = re.compile(
    r"(?:^\s*new\b|\b(?:create|build|design|add|introduce)\b)\s+(?:[\w-]+\s+){0,3}workflows?\b"
    r"(?!\s+(?:docs?|documentation|README|description|example|comments?|wording)\b)"
    r"|\b(?:change|redesign|rework|replace|restructure|revise|split|merge|parallelize|add|remove)\b"
    r"\s+(?:(?:the|a|an|new|workflow|writer|agent|review|reviewer|host|execution|and|or)\s+)*"
    r"(?:topology|authority|authorization|permissions?|isolation|verification|verifier|approval|stages?|leaves|leaf|DAG)\b"
    r"(?!\s+(?:docs?|documentation|README|description|example|comments?|wording|label|message)\b)"
    r"|\b(?:authority|authorization|permissions?|isolation|verification|topology)\s+(?:redesign|changes?|migration|overhaul)\b"
    r"|(?:新增|新建|设计|创建).{0,12}工作流(?!文案|文档|说明)"
    r"|(?:调整|修改|重构|重新设计|变更)(?:工作流|作者|审查者|执行|的)*(?:拓扑|权限|隔离|验证|验收)(?!文案|文档|说明)",
    re.IGNORECASE,
)


def recommendation(config: dict, *, dossier: bool = False, task_file: dict | None = None) -> list[dict]:
    if dossier:
        return []
    if not any(_NEW_WORK.search(t) for t in (config["goal"], config["inputs"]["task_text"],
                                            (task_file or {}).get("text")) if t):
        return []
    return [{"code": RECOMMENDATION, "severity": "info",
             "message": "Consider --with-design-council for independent proposals before authoring this workflow change."}]


def _disputes(state: State, prior: dict, items: tuple[dict, ...], paths: list[str] | None) -> list[dict]:
    """An exchange can quote disputed claims and cite sources, never forward whole peer responses."""
    if not items:
        raise ValueError("A second council round requires disputed claims")
    repo = GitMaterials(Path(state.project(prior["project"])["repo"]))
    refs = {row["snapshot_ref"] for row in prior.get("research", {}).get("snapshots", ())}
    refs.update(p["receipt"]["output_sha256"] for p in prior["rounds"][0]["proposals"])
    for item in items:
        _dossier.require_ordinary_inputs(item)
        if (not isinstance(item, dict) or item.keys() != {"category", "claim", "references"}
                or item["category"] not in ("authority", "correctness", "capability", "cost")
                or not nonblank_text(item["claim"]) or not isinstance(item["references"], list) or not item["references"]
                or not all(nonblank_text(ref) for ref in item["references"])):
            raise ValueError("Supply a disputed authority, correctness, capability or cost claim with checkable references")
        for ref in item["references"]:
            if ref in refs:
                continue
            path, _, anchor = ref.partition("#L")
            path = assets.relative_input_path(path)
            if paths is not None and not any(path == p or path.startswith(p + "/") for p in paths):
                raise ValueError("Disputed claim reference is outside the council repository grant")
            text, _ = _sources._read_committed_blob(repo, prior["repo_oid"], path)
            if anchor and (not anchor.isdecimal() or not 1 <= int(anchor) <= len(text.splitlines())):
                raise ValueError("Disputed claim reference is outside the frozen source")
    return list(items)


def _research(state: State, config: dict, request: dict) -> dict:
    result = research.execute_readonly_research(state, config["project"], request, public_only=True,
                                                wall_seconds=config["budget"]["wall_seconds"])
    return _dossier.research_evidence(result)


def _prepare_round(state, stub, opts, staging):
    config, admission = stub["config"], stub["admission"]
    meta: dict = {"native": opts.leaf_runner is None, "workflow": stub["workflow"]["id"]}
    attachment = None
    if prior_file := opts.council_round_one:
        prior = _dossier.read_opening(state, config["project"], prior_file)
        disputes = _disputes(state, prior, opts.council_disputes, config["inputs"].get("repo_view", {}).get("paths"))
        ref = {k: prior[k] for k in ("run_id", "dossier_sha256", "repo_oid")}
        meta.update(prior=ref, disputed_claims=disputes)
        attachment = {"round": 2, "disputed_claims": disputes, "source_trust": prior["source_trust"],
                      "execution_authorized": False, **({"research": prior["research"]} if prior.get("research") else {})}
    elif opts.council_disputes:
        raise ValueError("Use --council-round-one to identify the opening proposals")
    elif opts.council_research is not None:
        attachment = _research(state, config, opts.council_research)
        meta["research"] = {"run_id": attachment["run_id"], "digest": canonical_sha256(attachment)}
    admission["council_round"] = meta
    if not attachment:
        return None
    directory = Path(staging.enter_context(TemporaryDirectory(dir=state.root)))
    path = directory / ("disputed-claims.json" if meta.get("prior") else "public-research.json")
    assets.write_immutable_record(path, attachment)
    meta["attachment_sha256"] = sha256_bytes(path.read_bytes())
    return path


def _critic_config(config, remaining, council):
    """Inherit facts, constraints and routing ceilings, excluding the writer's authority and controls."""
    routing = {k: v for k, v in config["routing"].items() if k in ("allowed_backends", "codex_config", "backend_configs")}
    inputs = {k: v for k, v in config["inputs"].items()
              if k in ("task_text", "task_file", "context_files", "source_excerpts", "extra", "problem_brief", "repo_view")}
    budget = profiles.declared_budget(config["budget"])
    budget.update(wall_seconds=remaining, max_rounds=1)
    if budget.get("leaf_timeout_seconds"):
        budget["leaf_timeout_seconds"] = min(remaining, budget["leaf_timeout_seconds"])
        if budget.get("inactivity_timeout_seconds"):
            budget["inactivity_timeout_seconds"] = min(budget["leaf_timeout_seconds"], budget["inactivity_timeout_seconds"])
    return {"project": config["project"], "workflow": council, "goal": config["goal"],
            "inputs": inputs, "routing": routing, "budget": budget, "project_skills": config["project_skills"],
            "auto_accept": True}


def _compose(state, config, opts, launch, council):
    if not opts.auto_advance:
        raise ValueError("Cannot freeze Forge with an unexecuted council. Use --preview or attach a sealed --evidence-file.")
    if opts.council_round_one and not opts.council_disputes:
        raise ValueError("Use --evidence-file for an existing dossier, or provide --council-disputes for a focused exchange")
    started = measure_tick(opts.clock)
    prior = opts.council_round_one
    repo = Path(config.get("workspace_dir") or state.project(config["project"])["repo"])
    oid = worktree.git_head(repo)
    if config["inputs"].get("repo_view", {}).get("commit", oid) != oid:
        raise ValueError("The council repository grant differs from the Forge workspace baseline")
    remaining = config["budget"]["wall_seconds"]
    while True:
        options = StartOptions(
            leaf_runner=opts.leaf_runner, clock=opts.clock, on_event=opts.on_event,
            heartbeat_interval_seconds=opts.heartbeat_interval_seconds, evidence_files=opts.evidence_files,
            council_research=None if prior else opts.council_research, council_neutral_lessons=opts.council_neutral_lessons,
            council_round_one=prior, council_disputes=opts.council_disputes if prior else (),
            repo_view=oid if opts.leaf_runner is None else None,
        )
        run = launch(state, raw_config=_critic_config(config, remaining, council), options=options)
        if run["status"] != "completed":
            missing = [f"{path} ({family})" for path, family in run["admission"]["independent_families"].items()
                       if run["node_states"][path]["status"] != "completed"]
            detail = f" Missing proposals from {', '.join(missing)}." if missing else ""
            raise ValueError(f"Design council {run['run_id']} stopped at {run['status']}.{detail} Forge has not started.")
        dossier = Path(run["design_dossier"]["path"])
        if prior or not opts.council_disputes:
            return dossier
        prior = dossier
        remaining = int(config["budget"]["wall_seconds"] - (measure_tick(opts.clock) - started))


def _writer_paths(run: dict) -> list[str]:
    return [leaf["path"] for leaf in run["leaves"] if graph_contracts.is_workspace_writer_leaf(leaf)]


def require_ordinary_feedback(run: dict, material: object) -> None:
    """Operator feedback reaches the same readers as the original brief."""
    if "council_round" in run["admission"] or _writer_paths(run):
        _dossier.require_ordinary_inputs(material)


def prepare(state: State, stub: dict, opts: StartOptions, staging: ExitStack, launch, bundled: dict,
            frozen: _snapshots.FrozenInputs) -> None:
    """Compose outside the agent graph. Only the sealed evidence crosses the writer boundary."""
    council = bundled.get("design_council")
    config, admission = stub["config"], stub["admission"]
    writers = _writer_paths(stub)
    if writers or bundled.get("common_premise"):
        _dossier.require_ordinary_inputs([frozen.context, config["inputs"].get("carryover_blockers")])
        dossier = _dossier.import_evidence(state, config["project"], frozen.evidence)
        if dossier:
            if bundled.get("common_premise") or opts.with_design_council:
                raise ValueError("Opening critics cannot receive prior proposals. Use a focused exchange for disputed claims.")
            _bind_writer(admission, writers, dossier)
    if not (opts.with_design_council or opts.council_research is not None or opts.council_disputes
            or opts.council_round_one or opts.council_neutral_lessons or bundled.get("common_premise")):
        return
    started = measure_tick(opts.clock)
    if opts.council_round_one and opts.council_research is not None:
        raise ValueError("A focused council exchange reuses the original research")
    if opts.with_design_council:
        if not council:
            raise ValueError("--with-design-council requires template-forge")
        path = _compose(state, config, opts, launch, council)
        attached = frozen.attach_host_evidence(path, operator_files=len(opts.evidence_files))
        if dossier := _dossier.import_evidence(state, config["project"], [attached]):
            _bind_writer(admission, writers, dossier)
    elif bundled.get("common_premise"):
        if path := _prepare_round(state, stub, opts, staging):
            frozen.attach_host_evidence(path, operator_files=len(opts.evidence_files))
    elif (opts.council_research is not None or opts.council_disputes or opts.council_round_one or opts.council_neutral_lessons):
        raise ValueError("Council research and exchanges require an explicit design council")
    if opts.with_design_council or opts.council_research is not None:
        admission["council_elapsed_seconds"] = max(0.0, measure_tick(opts.clock) - started)


def _bind_writer(meta: dict, writers: list[str], dossier: dict) -> None:
    if len(writers) != 1:
        raise ValueError("A design dossier requires an unambiguous writer handoff")
    meta["writer_handoff"] = {**dossier, "writer": writers[0]}


def admit_writer(stub: dict, opts: StartOptions, pins: dict) -> None:
    dossier = stub["admission"].get("writer_handoff")
    if not dossier:
        if opts.with_design_council:
            raise ValueError("Composed Forge requires a sealed council dossier")
        return
    path = dossier["writer"]
    native = opts.leaf_runner is None
    policy = _provenance.writer_isolation(pins[path], native=native)
    advisory = dossier["web_material_used"] and any(v != "enforced" for v in policy["effective"].values())
    trusted = advisory and opts.trust_advisory_writer_egress
    stub["admission"]["writer_handoff"] = {
        **dossier, **policy, "writer": path, "native": native, "trust_advisory_writer_egress": trusted,
        "requires_inspection": advisory and not trusted,
        "residual_risk": ("Untrusted web content reaches a writer with incomplete isolation. "
                          "No additional network access is granted.") if advisory else None,
    }
