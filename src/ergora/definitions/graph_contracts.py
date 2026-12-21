"""Validate compiled workflow topology and bind semantic roles without runtime dependencies."""

from __future__ import annotations

import re
from collections.abc import Iterable
from graphlib import TopologicalSorter
from pathlib import PurePosixPath
from typing import Any, NamedTuple

ENGINEERING_REVIEW_CONTRACT = "engineering-review-v1"
EVIDENCE_REPORT_CONTRACT = "evidence-report-v1"
RESPONSE_CONTRACTS = frozenset({ENGINEERING_REVIEW_CONTRACT, EVIDENCE_REPORT_CONTRACT})

_PRESET_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_PRESET_VERSION_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")


def response_binding(composition: dict) -> dict[str, str]:
    return {"response_contract": composition["response_contract"]} if "response_contract" in composition else {}


def preset_id(value: object, label: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 64 or _PRESET_ID_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a canonical lowercase kebab identifier: {value!r}")
    return value


def preset_version(value: object, label: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 64 or _PRESET_VERSION_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a valid semantic version: {value!r}")
    return value


def preset_leaf_path(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.startswith("root/"):
        raise ValueError(f"{label} must be a root-anchored leaf path: {value!r}")
    parts = value.split("/")
    if len(parts) < 2 or any(not 1 <= len(part) <= 64 or _PRESET_ID_RE.fullmatch(part) is None for part in parts):
        raise ValueError(f"{label} must contain valid path segments: {value!r}")
    return value


def has_workspace_permission(scopes: Any) -> bool:
    return isinstance(scopes, list) and any(
        isinstance(item, str) and (item == "workspace" or item.startswith("workspace/"))
        for item in scopes
    )


def blind_permissions_forbidden(permissions: Any) -> bool:
    """A blind preset may only read non-workspace material, offline."""
    return (not isinstance(permissions, dict) or has_workspace_permission(permissions.get("read"))
            or any(permissions.get(key) for key in ("write", "shell", "network")))


def fact_rich_blind_permissions_forbidden(permissions: Any) -> bool:
    """A fact-rich narrative-blind leaf must declare read-only workspace access offline, never write, shell, or network."""
    return (
        not isinstance(permissions, dict)
        or not isinstance(permissions.get("read"), list)
        or "workspace" not in permissions["read"]
        or any(permissions.get(key) for key in ("write", "shell", "network"))
    )


FACT_RICH_FORBIDDEN_REPO_PARTS = frozenset({".git", ".ergora"})


def has_fact_rich_forbidden_repo_part(rel_path: str) -> bool:
    """Return True if any path segment targets a forbidden control directory (.git or .ergora)."""
    normalized = rel_path.replace("\\", "/").lstrip("/")
    return any(part.lower() in FACT_RICH_FORBIDDEN_REPO_PARTS for part in PurePosixPath(normalized).parts)


def check_fact_rich_repo_paths(paths: Iterable[str], *, label: str = "Repository view") -> None:
    """Fail closed if any exposed repository path traverses .git or .ergora under fact_rich_narrative_blind."""
    for item in paths:
        if isinstance(item, str) and item and has_fact_rich_forbidden_repo_part(item):
            raise ValueError(f"{label} exposes forbidden control directory path {item!r} for fact_rich_narrative_blind")


def has_context_resource(doc: dict[str, Any] | None) -> bool:
    if not isinstance(doc, dict):
        return False
    resources = doc.get("resources")
    if not isinstance(resources, list):
        defn = doc.get("definition")
        resources = defn.get("resources") if isinstance(defn, dict) else None
    return isinstance(resources, list) and any(isinstance(r, dict) and r.get("kind") == "context" for r in resources)


def workflow_identity(reference: dict, definition: dict, path: str, lineage: tuple) -> tuple:
    if path != "root" and definition.keys() & {"trial_roles", "benchmark_roles"}:
        raise ValueError(f"Only the root workflow can declare trial_roles or benchmark_roles: {path}")
    if path != "root" and definition.keys() & {"revise_routes", "stop_on"}:
        raise ValueError(f"Only the root workflow can declare revise_routes or stop_on: {path}")
    if path != "root" and "completion" in definition:
        raise ValueError(f"Only the root workflow can declare a completion policy: {path}")
    schema_version = definition.get("schema_version")
    if type(schema_version) is not int or schema_version != 1:
        raise ValueError(f"Unsupported Workflow definition schema version: {schema_version!r}")
    identity = (reference["id"], reference["version"], reference["digest"])
    if identity in lineage:
        raise ValueError(f"Workflow reference cycle at {path}")
    return identity


VALID_STAGES = frozenset({"planning", "contract", "execution", "review", "other"})
PLANNER_ROLES = frozenset({"experiment-planner", "planner", "proposer"})


class TrialRoles(NamedTuple):
    writer: str
    reviewer: str
    planner: str | None = None

    def bindings(self) -> dict[str, str]:
        return {name: path for name, path in self._asdict().items() if path is not None}

    @property
    def revision_target(self) -> str:
        return self.planner or self.writer


class BenchmarkRoles(NamedTuple):
    job: str
    planner: str
    reviewer: str


def benchmark_paths(slots: tuple[dict, dict, dict]) -> BenchmarkRoles:
    job, planner, reviewer = slots
    return BenchmarkRoles(job["path"], planner["path"], reviewer["path"])


def web_search_granted(leaf: dict) -> bool:
    """Only production and planning roles can use the scoped search capability."""
    network = leaf["permissions"]["network"]
    if network == []:
        return False
    if (leaf.get("role") not in PLANNER_ROLES | {"implementer", "kernel-tuner", "performance-analyst"}
            or "capability" in leaf or leaf.get("stage") == "review"
            or leaf.keys() & {"review_requirement", "response_contract", "required_host_check"}):
        raise ValueError(f"Agent {leaf.get('path')} must stay offline (permissions.network must be empty)")
    if "web_search" in network and network != ["web_search"]:
        raise ValueError("web_search cannot grant additional network origins")
    return network == ["web_search"]


def is_search_reader(leaf: dict) -> bool:
    """A networked reader needs Task MCP and never qualifies as an offline reviewer."""
    perms = leaf.get("permissions") or {}
    return (not perms.get("write") and not perms.get("shell") and perms.get("network") == ["web_search"]
            and web_search_granted(leaf))


def is_workspace_writer_leaf(leaf: dict) -> bool:
    perms = leaf.get("permissions") or {}
    return bool(
        "capability" not in leaf and not leaf.get("readonly_safe")
        and isinstance(perms.get("write"), list) and "workspace" in perms["write"]
        and perms.get("shell") and (not perms.get("network") or web_search_granted(leaf))
    )


def _dependencies(nodes: dict) -> dict:
    """Expand workflow entry gates separately from scope completion and all-joins."""
    edges: dict = {}
    children: dict = {}
    for path, node in nodes.items():
        parent = node.get("parent")
        before = list(node.get("depends_on", ()))
        if set(before) - nodes.keys() or (parent and nodes.get(parent, {}).get("kind") != "workflow"):
            raise ValueError(f"Unknown graph dependency or parent at {path}")
        if parent:
            children.setdefault(parent, []).append(path)
            if node["kind"] != "join":
                before.append((parent,))
        if node["kind"] == "workflow":
            edges[(path,)] = before
            edges[path] = [(path,)]
        else:
            edges[path] = before
    for parent, members in children.items():
        edges[parent].extend(members)
    sources, result = {}, {}
    positions = {p: i for i, p in enumerate(nodes)}
    for key in TopologicalSorter(edges).static_order():
        # A populated workflow exports its children, excluding its entry gate.
        before = children.get(key, edges[key])
        paths = {p for dependency in before for p in sources[dependency]}
        if nodes.get(key, {}).get("kind") in {"agent", "tool"}:
            result[key] = sorted(paths, key=positions.__getitem__)
            paths = {key}
        sources[key] = paths
    return result


def flatten_composition_leaves(composition: dict) -> list[dict]:
    instances = composition["instances"]
    nodes = {node["path"]: node for node in instances}
    if len(nodes) != len(instances):
        raise ValueError("Duplicate graph instance path")
    deps = _dependencies(nodes)
    leaves = []
    for path, item in nodes.items():
        if path not in deps:
            continue
        perms = item["permissions"]
        leaf = {"path": path, "role": item.get("role", "tool"), "depends_on": deps[path],
                "permissions": dict(perms), "readonly_safe": not any(perms.get(k) for k in ("write", "shell", "network"))}
        if item["kind"] == "tool":
            leaf["capability"] = item["capability"]
        else:
            web_search_granted(item)
            leaf["ref"] = dict(item["ref"])
            leaf.update({key: item[key] for key in ("stage", "min_start_seconds", "required_host_check") if key in item})
            if leaf["role"] == "reviewer":
                leaf["review_requirement"] = item.get("review_requirement", "required")
        leaves.append(leaf)
    return leaves


def ancestors_map(leaves) -> dict[str, set[str]]:
    """Resolve all strict ancestors without assuming manifest order."""
    deps = {leaf["path"]: leaf.get("leaf_depends_on", leaf.get("depends_on", ())) for leaf in leaves}
    if len(deps) != len(leaves):
        raise ValueError("Duplicate leaf path")
    result: dict[str, set[str]] = {}
    for path in TopologicalSorter(deps).static_order():
        if path not in deps:
            raise ValueError(f"Unknown leaf dependency: {path}")
        result[path] = {ancestor for dep in deps[path] for ancestor in (dep, *result[dep])}
    return result


def has_workspace_writer_ancestor(leaves, path: str) -> bool:
    ancestors = ancestors_map(leaves).get(path, set())
    return any(item["path"] in ancestors and is_workspace_writer_leaf(item) for item in leaves)


def _bindings(declared, fields: tuple[str, ...], label: str) -> dict:
    if not isinstance(declared, dict) or set(declared) != set(fields):
        raise ValueError(f"Invalid {label} keys")
    paths = [preset_leaf_path(declared[key], label) for key in fields]
    if len(set(paths)) != len(paths) or any(len(path) > 256 for path in paths):
        raise ValueError(f"Invalid or repeated {label} path")
    return dict(zip(fields, paths, strict=True))


def is_readonly_agent(leaf: dict) -> bool:
    perms = leaf.get("permissions") or {}
    return bool(leaf.get("readonly_safe") and "capability" not in leaf
                and not any(perms.get(k) for k in ("write", "shell", "network")))


def is_required_reviewer(leaf: dict) -> bool:
    return leaf.get("role") == "reviewer" and leaf.get("review_requirement") == "required" and is_readonly_agent(leaf)


def is_independent_reviewer(producer: dict, reviewer: dict) -> bool:
    return bool(producer.get("ref") and reviewer.get("ref") and producer["ref"] != reviewer["ref"])


def resolve_host_check_writers(leaves, *, ancestry=None) -> dict[str, dict]:
    """Bind each host check to the sole workspace writer upstream of its reviewer."""
    reviewers = [leaf for leaf in leaves if "required_host_check" in leaf]
    if not reviewers:
        return {}
    if ancestry is None:
        ancestry = ancestors_map(leaves)
    writers = {leaf["path"]: leaf for leaf in leaves if is_workspace_writer_leaf(leaf)}
    bindings = {}
    for reviewer in reviewers:
        path = reviewer["path"]
        upstream = writers.keys() & ancestry[path]
        if len(upstream) != 1:
            raise ValueError(f"required_host_check at {path} requires a unique workspace writer ancestor")
        writer_path, = upstream
        writer = writers[writer_path]
        if not is_required_reviewer(reviewer) or not is_independent_reviewer(writer, reviewer):
            raise ValueError(f"required_host_check at {path} requires an independent required reviewer")
        bindings[path] = writer
    return bindings


def _trial_candidates(leaves, writer, ancestry):
    path = writer["path"]
    planners = [item for item in leaves if item["path"] in ancestry[path]
                and item.get("role") in PLANNER_ROLES and is_readonly_agent(item)
                and "workspace" in item["permissions"]["read"]]
    reviewers = [item for item in leaves if path in ancestry[item["path"]]
                 and is_required_reviewer(item) and is_independent_reviewer(writer, item)]
    return planners, reviewers


def resolve_trial_roles(leaves, *, declared=None, blind_paths=frozenset(), require_trial=False, ancestry=None) -> TrialRoles | None:
    """Only the root declaration confers trial authority, never the shape of a graph."""
    if declared is None:
        if require_trial:
            raise ValueError("Optimization workflow requires root trial_roles")
        return None
    fields = TrialRoles._fields if isinstance(declared, dict) and "planner" in declared else ("writer", "reviewer")
    slots = TrialRoles(**_bindings(declared, fields, "trial_roles"))
    if blind_paths.intersection(slots):
        raise ValueError("trial_roles cannot assign a blind leaf")
    writers = [item for item in leaves if is_workspace_writer_leaf(item)]
    if len(writers) == 1 and writers[0]["path"] == slots.writer:
        planners, reviewers = _trial_candidates(leaves, writers[0],
                                                ancestry if ancestry is not None else ancestors_map(leaves))
        if (any(r["path"] == slots.reviewer for r in reviewers)
                and (slots.planner is None or any(p["path"] == slots.planner for p in planners))):
            return slots
    raise ValueError("trial_roles require a unique writer, independent required downstream reviewer "
                     "and a non-blind read-only workspace planner when declared")


def _benchmark_candidates(leaves, capability, declared):
    if any("capability" in item and ("ref" in item or item.get("role", "tool") != "tool") for item in leaves):
        raise ValueError("Agent leaf declares a tool capability where an Agent receipt is required")
    if any("capability" not in item and has_workspace_permission((item.get("permissions") or {}).get("write")) for item in leaves):
        raise ValueError("Benchmark does not permit workspace writers")
    if not isinstance(capability, str) or not capability.startswith("job."):
        raise ValueError("Benchmark requires a Job capability")
    jobs = [item for item in leaves if item.get("capability") == capability]
    planners = [item for item in leaves if item.get("role") == "experiment-planner" and is_readonly_agent(item)]
    reviewers = [item for item in leaves if is_required_reviewer(item)]
    if declared is not None:
        bound = BenchmarkRoles(**_bindings(declared, BenchmarkRoles._fields, "benchmark_roles"))
        jobs = [item for item in jobs if item["path"] == bound.job]
        planners = [item for item in planners if item["path"] == bound.planner]
        reviewers = [item for item in reviewers if item["path"] == bound.reviewer]
    return jobs, planners, reviewers


def resolve_benchmark_roles(leaves, rule, *, declared=None, ancestry=None) -> tuple[dict, dict, dict]:
    if ancestry is None:
        ancestry = ancestors_map(leaves)
    jobs, planners, reviewers = _benchmark_candidates(leaves, (rule.get("benchmark") or {}).get("capability"), declared)
    chains = ((job, plan, review) for plan in planners for job in jobs if job["path"] in ancestry[plan["path"]]
              for review in reviewers if plan["path"] in ancestry[review["path"]] and is_independent_reviewer(plan, review))
    result = next(chains, None)
    if result is None or next(chains, None) or rule.get("feedback_node") != result[2]["path"]:
        raise ValueError("Benchmark workflow differs from its Job grant or independent review contract")
    return result


def _control_ids(values, label):
    if (not 1 <= len(values) <= 8
            or any(not isinstance(v, str) or not re.fullmatch("[a-z0-9_-]{1,32}", v) for v in values)
            or len(set(values)) != len(values)):
        raise ValueError(f"Invalid or duplicate {label} identifiers")


def validate_revise_routes(policy: dict) -> None:
    if (not isinstance(policy, dict) or policy.keys() != {"source", "default", "routes"}
            or not isinstance(policy["routes"], dict)):
        raise ValueError("Invalid revise_routes declaration")
    _control_ids(policy["routes"], "revise_routes")
    for path in (policy["source"], policy["default"], *policy["routes"].values()):
        if len(preset_leaf_path(path, "revise_routes")) > 256:
            raise ValueError("Invalid revise_routes path length")


def _verify_stop(policy, by_path):
    if (not isinstance(policy, dict) or policy.keys() != {"producer", "dispositions"}
            or not isinstance(policy["dispositions"], list)):
        raise ValueError("Invalid stop_on declaration")
    _control_ids(policy["dispositions"], "stop_on")
    producer = by_path.get(preset_leaf_path(policy["producer"], "stop_on"))
    if not producer or not is_readonly_agent(producer):
        raise ValueError("stop_on producer must be a compiled read-only Agent")


class _Topology(NamedTuple):
    leaves: list[dict]
    ancestry: dict[str, set[str]]


def host_check_revision_error(leaves, reset: set[str]) -> str | None:
    """A frozen host check snapshot can certify only its dispatch round."""
    retained = [leaf["path"] for leaf in leaves if "required_host_check" in leaf and leaf["path"] not in reset]
    if retained:
        return f"Revision must rerun required_host_check reviewers: {', '.join(retained)}"
    return None


def _revision_scope(target, by_path, ancestry):
    reset = {path for path, deps in ancestry.items() if path == target or target in deps}
    if error := host_check_revision_error(by_path.values(), reset):
        raise ValueError(f"Invalid revision target {target}. {error}")
    return reset


def _verify_control(graph, bindings, rule, blind_paths, slots):
    leaves, ancestry = graph
    by_path = {leaf["path"]: leaf for leaf in leaves}
    if "stop_on" in bindings:
        _verify_stop(bindings["stop_on"], by_path)
    if "revise_routes" not in bindings and "revise_routes" not in rule:
        if "revise_from" in rule:
            reset = _revision_scope(rule["revise_from"], by_path, ancestry)
            if slots and not {slots.writer, slots.reviewer} <= reset:
                raise ValueError("revise_from must rerun the trial writer and reviewer against the entering incumbent")
        return
    policy = bindings.get("revise_routes", rule.get("revise_routes"))
    validate_revise_routes(policy)
    if ("benchmark" in rule or "benchmark_roles" in bindings or "revise_from" in rule
            or rule.get("revise_routes", policy) != policy):
        raise ValueError("Conflicting revise_routes and loop policy")
    source = by_path.get(policy["source"])
    if not source or "capability" in source:
        raise ValueError("revise_routes source must be a compiled Agent")
    required = {policy["source"], rule.get("feedback_node", policy["source"])}
    if slots:
        required.update((slots.writer, slots.reviewer))
    _verify_targets(policy, by_path, required, blind_paths, ancestry)


def _verify_targets(policy, by_path, required, blind_paths, ancestry):
    for target in {policy["default"], *policy["routes"].values()}:
        reset = _revision_scope(target, by_path, ancestry)
        if not required <= reset or reset & blind_paths:
            raise ValueError(f"revise_routes target {target} misses required leaves or resets a blind leaf")
        if not any(by_path[p]["role"] != "reviewer" or ancestry[p] & reset for p in reset):
            raise ValueError(f"revise_routes target {target} has no revision producer")


def verify_compiled_roles(composition: dict) -> _Topology:
    """Check root declarations before hashing, without consulting a live run or catalog."""
    if any("stage" in node and (node["kind"] != "agent" or not isinstance(node["stage"], str) or node["stage"] not in VALID_STAGES)
           for node in composition["instances"]):
        raise ValueError("Invalid agent stage")
    if any("min_start_seconds" in node and (node["kind"] != "agent" or type(node["min_start_seconds"]) is not int
            or not 0 <= node["min_start_seconds"] <= 3600) for node in composition["instances"]):
        raise ValueError("Invalid Agent min_start_seconds")
    leaves = flatten_composition_leaves(composition)
    graph = _Topology(leaves, ancestors_map(leaves))
    resolve_host_check_writers(leaves, ancestry=graph.ancestry)
    if composition.keys() & {"revise_routes", "stop_on", "trial_roles"}:
        slots = _admit_trial(leaves, None, composition, frozenset(), graph.ancestry)
        _verify_control(graph, composition, {}, frozenset(), slots)
    if "benchmark_roles" in composition:
        roles = _bindings(composition["benchmark_roles"], BenchmarkRoles._fields, "benchmark_roles")
        capability = next((item.get("capability") for item in leaves if item["path"] == roles["job"]), None)
        resolve_benchmark_roles(leaves, {"benchmark": {"capability": capability}, "feedback_node": roles["reviewer"]},
                                declared=roles, ancestry=graph.ancestry)
    return graph


def _verify_workspace_loop(leaves, blind_paths, ancestry) -> None:
    writers = [leaf for leaf in leaves if is_workspace_writer_leaf(leaf)]
    if len(writers) != 1:
        raise ValueError("Workspace loop requires a unique workspace writer")
    writer, = writers
    if not any(is_required_reviewer(r) and is_independent_reviewer(writer, r) and writer["path"] in ancestry[r["path"]]
               and r["path"] not in blind_paths for r in leaves):
        raise ValueError("Workspace loop requires an independent required downstream reviewer")
    if not blind_paths <= ancestry[writer["path"]]:
        raise ValueError("Blind proposals must precede the workspace writer")


def _verify_blind(leaves, paths, ancestry, fact_rich_paths=frozenset()):
    if (paths | fact_rich_paths) - ancestry.keys():
        raise ValueError("Unknown blind leaf")
    # A purely read-only graph may narrow existing read scopes to a blind text projection.
    writers = {item["path"] for item in leaves if is_workspace_writer_leaf(item)}
    for leaf in leaves:
        if leaf["path"] in paths and (not is_readonly_agent(leaf) or writers & ancestry[leaf["path"]]
                                     or (writers and blind_permissions_forbidden(leaf["permissions"]))):
            raise ValueError("blind_problem_brief cannot access a workspace or writer evidence")
        if leaf["path"] in fact_rich_paths and (
            not is_readonly_agent(leaf) or writers & ancestry[leaf["path"]]
            or fact_rich_blind_permissions_forbidden(leaf["permissions"])
        ):
            raise ValueError("fact_rich_narrative_blind must stay read-only, offline, and free of writer evidence")


def admit_workflow_topology(
    leaves, *, runtime_kind=None, bindings=None, blind_paths=frozenset(),
    fact_rich_blind_paths=frozenset(), rule=None,
) -> TrialRoles | None:
    """Verify the effective graph after projection and loop selection."""
    return _admit_graph(
        _Topology(leaves, ancestors_map(leaves)), runtime_kind, bindings or {},
        blind_paths, rule or {}, fact_rich_blind_paths=fact_rich_blind_paths,
    )


def _admit_graph(graph, runtime_kind, bindings, blind_paths, rule, *, fact_rich_blind_paths=frozenset()):
    leaves, ancestry = graph
    for leaf in leaves:
        if "capability" not in leaf and (leaf.get("permissions") or {}).get("network"):
            web_search_granted(leaf)
    _verify_blind(leaves, blind_paths, ancestry, fact_rich_blind_paths)
    all_blind = blind_paths | fact_rich_blind_paths
    if "benchmark" in rule:
        if "benchmark_roles" in bindings and not isinstance(bindings["benchmark_roles"], dict):
            raise ValueError("Invalid benchmark_roles declaration")
        if all_blind or "trial_roles" in bindings:
            raise ValueError("Blind projections and trial_roles are incompatible with benchmark loops")
        _verify_control(graph, bindings, rule, all_blind, None)
        resolve_benchmark_roles(leaves, rule, declared=bindings.get("benchmark_roles"), ancestry=ancestry)
        return None
    if "benchmark_roles" in bindings:
        raise ValueError("benchmark_roles require a benchmark loop")
    if runtime_kind in {"optimization-loop", "workspace-loop"}:
        _verify_workspace_loop(leaves, all_blind, ancestry)
    slots = _admit_trial(leaves, runtime_kind, bindings, all_blind, ancestry)
    _verify_control(graph, bindings, rule, all_blind, slots)
    return slots


def _admit_trial(leaves, runtime_kind, bindings, blind_paths, ancestry):
    if runtime_kind == "workspace-loop" and (blind_paths or "trial_roles" in bindings):
        raise ValueError("Blind projections and trial_roles are incompatible with workspace-loop")
    if blind_paths and runtime_kind == "optimization-loop":
        proposals = [item for item in leaves if item["path"] in blind_paths and item["role"] in PLANNER_ROLES]
        if len(proposals) != 1:
            raise ValueError("Blind optimization forks require a single blind proposal")
        if "trial_roles" not in bindings:
            return None
    if "trial_roles" in bindings and not isinstance(bindings["trial_roles"], dict):
        raise ValueError("Invalid trial_roles declaration")
    return resolve_trial_roles(leaves, declared=bindings.get("trial_roles"), blind_paths=blind_paths,
                               require_trial=runtime_kind == "optimization-loop", ancestry=ancestry)


def compiled_semantic_summary(composition: dict, *, runtime_kind=None, protected_projections=None,
                              revise_from=None, final_accept=None) -> dict:
    """Derive stable comparison fields from compiled instances and host policy."""
    graph = verify_compiled_roles(composition)
    leaves = graph.leaves
    protected = dict(sorted((protected_projections or {}).items()))
    blind = frozenset(p for p, mode in protected.items() if mode == "blind_problem_brief")
    fact_rich = frozenset(p for p, mode in protected.items() if mode == "fact_rich_narrative_blind")
    if "benchmark_roles" in composition:
        slots = None
        if blind or fact_rich:
            raise ValueError("Blind projections are incompatible with benchmark loops")
    else:
        slots = _admit_graph(graph, runtime_kind, composition, blind, {}, fact_rich_blind_paths=fact_rich)
    writers = [item for item in leaves if is_workspace_writer_leaf(item)]
    reviews = [item for item in leaves if is_required_reviewer(item)]
    root = next(node for node in composition["instances"] if node["path"] == "root")
    if revise_from is not None and revise_from not in {item["path"] for item in leaves}:
        raise ValueError("revise_from must select a compiled leaf")
    return {
        "runtime_kind": runtime_kind or ("optimization-loop" if slots else "custom-unclassified"),
        "workspace_writers": sorted(item["path"] for item in writers),
        "required_reviewers": sorted(item["path"] for item in reviews),
        "reviewer_independence": {r["path"]: all(is_independent_reviewer(w, r) for w in writers)
                                  for r in sorted(reviews, key=lambda item: item["path"])},
        "trial_slots": slots.bindings() if slots else None,
        "revise_from": revise_from if revise_from is not None else slots.revision_target if slots else None,
        "protected_projections": protected,
        "external_capabilities": sorted({item["capability"] for item in leaves if "capability" in item}),
        "output_ports": sorted(root["outputs"]),
        "final_accept": dict(final_accept) if isinstance(final_accept, dict) else final_accept,
    }


class RouteBlocked(ValueError):
    """A selected route cannot execute at the identified graph instance."""

    def __init__(self, instance: str, reason: str):
        super().__init__(f'{reason} ({instance})')
        self.instance, self.reason = instance, reason


def fixed_check_review(graph: dict) -> tuple[dict, dict] | None:
    """Recognize the standalone, source-bound review with one fixed-check control edge."""
    instances = graph['instances']
    gates = [node for node in instances if node['kind'] == 'verify-fixed-check']
    if not gates:
        return None
    gate = gates[0]
    message = 'Fixed-check review requires one root gate and one frozen review workflow'
    if (
        len(gates) != 1
        or gate['parent'] != 'root'
        or gate['depends_on']
        or gate['inputs'] != {'source': {'input': 'check'}}
    ):
        raise RouteBlocked(gate['path'], message)
    root = instances[0]
    inputs = {'task': {'input': 'task'}}
    gate_path = gate['path']
    root_children = [node for node in instances if node['parent'] == 'root' and node['path'] != gate_path]
    if len(root_children) != 1 or root['inputs'] != {**inputs, 'check': {'input': 'check'}}:
        raise RouteBlocked(root['path'], message)
    review, = root_children
    if (
        review['kind'] != 'workflow'
        or review['inputs'] != inputs
        or review['depends_on'] != [gate_path]
    ):
        raise RouteBlocked(review['path'], message)
    outputs = {'result': {'node': review['path'].rsplit('/', 1)[1], 'output': 'result'},
               'proof': {'node': gate_path.rsplit('/', 1)[1], 'output': 'result'}}
    if root['outputs'] != outputs:
        raise RouteBlocked(root['path'], 'Candidate check requires the original review result and any gate proof as separate outputs')
    return gate, _review_workflow_leaf(instances, review)


def candidate_check_reviewer(graph: dict, instance: str) -> tuple[dict, bool]:
    """Validate the nominated reviewer in its frozen workflow scope."""
    fixed = fixed_check_review(graph)
    if fixed is not None:
        if fixed[1]['path'] != instance:
            raise RouteBlocked(instance, 'Select the fixed-check graph\'s original gated review leaf')
        return fixed[1], True
    instances = graph['instances']
    nodes = {node['path']: node for node in instances}
    selected = nodes.get(instance)
    if selected is None or selected['kind'] != 'agent':
        raise RouteBlocked(instance, 'Candidate check requires a nominated Agent leaf')
    review = nodes[selected['parent']]
    return _review_workflow_leaf(instances, review), False


def _review_workflow_leaf(instances: list[dict], review: dict) -> dict:
    members = [node for node in instances if node['parent'] == review['path']]
    leaves = [node for node in members if node['kind'] == 'agent']
    joins = [node for node in members if node['kind'] == 'join']
    if len(members) != 2 or len(leaves) != 1 or len(joins) != 1:
        raise RouteBlocked(review['path'], 'Candidate check requires one review leaf and its all-join in the nominated workflow')
    leaf, = leaves
    join, = joins
    if (
        leaf['role'] != 'reviewer'
        or any(leaf['permissions'][name] for name in ('write', 'shell', 'network'))
        or leaf['depends_on']
        or leaf['inputs'] != {'task': {'input': 'task'}}
    ):
        raise RouteBlocked(leaf['path'], 'Candidate check requires a read-only review leaf consuming the unchanged root task')
    if (
        join['join'] != 'all'
        or join['depends_on'] != [leaf['path']]
        or review['outputs'] != {'result': {'node': join['path'].rsplit('/', 1)[1], 'output': 'result'}}
    ):
        raise RouteBlocked(review['path'], 'Candidate check requires the all-join result of its one review leaf')
    return leaf
