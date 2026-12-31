"""Host-owned workload comparisons, immutable qualification and Step 5B repair replay."""

import hashlib
import hmac
import math
import re
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager, nullcontext
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from statistics import fmean
from typing import Any, Literal, TypedDict, Unpack

from ergora._paths import IMPORT_ROOT
from ergora.configuration import projects
from ergora.definitions import agents, packages, skills, workflows
from ergora.identity import canonical_json_bytes, canonical_sha256, sha256_bytes
from ergora.improvement import rsi_artifacts
from ergora.improvement._scorer_fingerprint import canonical_module_ast_sha256
from ergora.runtime import landlock
from ergora.runtime.process import processes
from ergora.storage import assets
from ergora.storage.state import State

_SHA = re.compile("[0-9a-f]{64}")
_ARMS = ("before", "after")
_ROLES = ("incumbent", "simplified", "proposed")
IMPROVEMENT_OBJECTIVES = frozenset({"efficiency", "capability", "simplification", "reliability"})
COUNTERFACTUAL_CHECK = "template-forge.counterfactual"
_KINDS = {"review_fault", "review_clean", "development", "refactoring", "optimization",
          "standalone_skill", "read_only_qualification"}
_PRICING_RATE_FIELDS = ("uncached_input", "cached_input", "cache_write", "output", "reasoning")
_TOKEN_RATE_PAIRS = (
    ("uncached_input_tokens", "uncached_input"),
    ("cached_input_tokens", "cached_input"),
    ("cache_write_tokens", "cache_write"),
    ("output_tokens", "output"),
    ("reasoning_tokens", "reasoning"),
)
_TOKEN_COUNTERS = tuple(tok for tok, _ in _TOKEN_RATE_PAIRS)
_TOKEN_USAGE_ALLOWED = frozenset({
    *_TOKEN_COUNTERS,
    "backend",
    "model_id",
    "cache_tokens_incomplete",
    "total_tokens",
    "total_input_tokens",
    "input_tokens",
})
_SPLITS = frozenset({"dev", "sealed_holdout"})
_OPTIONAL_MANIFEST_FIELDS = frozenset({
    "improvement_objective",
    "pricing_table",
    "pricing_table_sha256",
    "split",
    "holdout_epoch",
    "max_holdout_queries",
})


def workload_oracle_sha256() -> str:
    """Pin the host verdict code independently of the executable supplying raw observations."""
    return canonical_module_ast_sha256(Path(__file__))


@dataclass(frozen=True)
class Binding:
    """Independent host expectations. Map installed kind/id/version to SHA-256 pins."""

    run_id: str
    leaf: str
    attempt: str
    round: int
    head: str
    product_inventory: dict[str, str]
    workload_id: str
    model_id: str
    routing_id: str
    grader_id: str
    defect_id: str
    workspace_sha256: str = ""

    def document(self) -> dict[str, Any]:
        data = asdict(self)
        if self.workspace_sha256 == "":
            del data["workspace_sha256"]
        labels = [v for k, v in data.items() if k not in {"round", "product_inventory"}]
        if not all(isinstance(v, str) and v.strip() for v in labels) or type(self.round) is not int or self.round < 1:
            raise ValueError("Missing counterfactual identity or round")
        if not re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", self.head):
            raise ValueError("Expected a full candidate HEAD")
        if self.workspace_sha256 and not _SHA.fullmatch(self.workspace_sha256):
            raise ValueError("Expected a workspace inventory SHA-256")
        if not isinstance(self.product_inventory, dict) or not self.product_inventory or not all(
            isinstance(name, str) and name.strip() and isinstance(pin, str) and _SHA.fullmatch(pin)
            for name, pin in self.product_inventory.items()
        ):
            raise ValueError("Expected a pinned product inventory")
        return data


def _bundle(path: Path, kind: str) -> tuple[dict, str]:
    digest, _, dirs = assets.inventory_tree(path, label="Counterfactual", max_directories=500,
                                            max_depth=32, reject_symlink_ancestors=True)
    owner = agents if kind == "agent" else workflows
    doc = owner.inspect_bundle(path, material=True)
    if doc["digest"] != digest:
        raise ValueError("Staged bundle changed during inspection")
    return doc, canonical_sha256([digest, dirs])


@dataclass(frozen=True)
class StagedWorkflow:
    """The candidate and ERGORA_VERIFY_DEPS_DIR layout used by exp verify."""

    candidate: Path
    deps: Path

    def _closure(self) -> tuple[dict, tuple[dict, ...], list, str]:
        root, tree = _bundle(self.candidate, "workflow")
        supplied = []
        pins = {}
        if not self.deps.is_dir() or assets.is_link(self.deps):
            raise ValueError("Missing staged dependency directory")
        for folder in self.deps.iterdir():
            if folder.name not in {"agent", "workflow"} or assets.is_link(folder) or not folder.is_dir():
                raise ValueError("Unexpected dependency kind")
            members = list(folder.iterdir())
            if not members:
                raise ValueError("Empty dependency group")
            for member in members:
                doc, dep_tree = _bundle(member, folder.name)
                if doc["digest"] != member.name:
                    raise ValueError("Staged dependency digest mismatch")
                pins[folder.name, member.name] = dep_tree
                supplied.append((folder.name, doc))
        # Compile exclusively from the staged pins. No ambient control library participates.
        refs = packages.dependency_closure(self.deps, root, supplied)
        if {(ref["kind"], ref["digest"]) for ref in refs} != pins.keys():
            raise ValueError("Expected the exact staged dependency closure")
        closure = [[kind, digest, value] for (kind, digest), value in sorted(pins.items())]
        return root, refs, closure, tree

    def digests(self) -> dict[str, str]:
        root, refs, closure, tree = self._closure()
        definition = root["definition"]
        product = {f"{ref['kind']}/{ref['id']}/{ref['version']}": ref["digest"] for ref in refs}
        product[f"workflow/{definition['id']}/{definition['version']}"] = root["digest"]
        if len(product) != 1 + len(refs):
            raise ValueError("Conflicting installed product versions")
        return {"workflow": root["digest"], "tree": tree, "dependencies": canonical_sha256(closure),
                "workflow_id": canonical_sha256(definition["id"]), "inventory": canonical_sha256(product)}

    def stage(self, destination: Path, *, arm_id: str, role: str, grant: dict,
              leaf_skills: Mapping[str, list[Path | str]] | None = None,
              activation_config: dict | None = None, runtime_config: dict | None = None,
              project_skills: tuple[Path, ...] = (), repo: Path | None = None,
              discover: Callable[[State, Path, dict], None] | None = None) -> "StagedArm":
        """Compile from the exact closure in a disposable library. Only the sealed manifest survives.

        For automatic activation pass the host's project Skill admission function bound to its
        run (project 'evaluation'). Forced selectors alone never witness automatic discovery.
        """
        root, refs, _, _ = self._closure()
        definition = root["definition"]
        deployment = (definition["id"], definition["version"], grant)
        config = deepcopy(activation_config or {})
        if any(destination.resolve().is_relative_to(p.resolve()) for p in (self.deps, self.candidate)):
            raise ValueError("Stage outside the original bundles")
        with tempfile.TemporaryDirectory(prefix="forge-stage-") as tmp:
            home = Path(tmp)
            for ref in refs:
                library = (agents if ref["kind"] == "agent" else workflows).library(home)
                library.import_bundle(self.deps / ref["kind"] / ref["digest"], expected_digest=ref["digest"])
            workflows.library(home).import_bundle(self.candidate, expected_digest=root["digest"])
            if discover is not None:
                if repo is None or leaf_skills:
                    raise ValueError("Discovery needs a repository and independent automatic selection")
                state = State(home)
                projects.create(state, "evaluation", repo)
                selected = {}
                for source in project_skills:
                    selector = _skill_selector(source)
                    if source.name in selected:
                        raise ValueError(f"Conflicting automatic Skill selectors for {source.name}")
                    imported = skills.import_bundle(state, "evaluation", source)
                    if skills.project_selector(imported["name"], imported["digest"]) != selector:
                        raise ValueError("Automatic project Skill changed during import")
                    selected[source.name] = selector
                config["project_skills"] = selected
                discover(state, destination, workflows.preview(home, *deployment))
            else:
                if project_skills:
                    raise ValueError("Automatic project Skills need a discovery runner")
                trees = _stage_skills(home, leaf_skills or {}, config)
                workflows.prepare_manifest(home, *deployment, destination, leaf_skill_root=trees)
        config["discovery"] = discover is not None
        arm = StagedArm(arm_id, role, destination, config, runtime_config or {})
        pins = arm.digests()
        if pins["workflow_digest"] != root["digest"] or pins["grant"] != grant:
            raise ValueError("Staged composition differs from the authorized workflow or grant")
        return arm


def _skill_selector(source: Path) -> str:
    digest, _, _ = assets.inventory_tree(source, reject_symlink_ancestors=True, max_directories=500, max_depth=32)
    name = skills.metadata(source)["name"]
    if name != source.name:
        raise ValueError("Skill directory differs from its declared name")
    return skills.project_selector(name, digest)


def _stage_skills(home: Path, bindings: Mapping[str, list[Path | str]], config: dict) -> Path | None:
    if not bindings:
        return None
    selection, sources = {}, {}
    for path, items in bindings.items():
        selection[path] = []
        for item in items:
            selector = _skill_selector(item) if isinstance(item, Path) else item
            if isinstance(item, Path):
                sources[selector] = item
            selection[path].append(selector)
    trees = home / "leaf-skills"
    workflows.stage_leaf_skills(trees, selection, indexed_leaves=set(config.get("task_mcp", ())),
                                indexed_only=config.get("indexed_only"), project_sources=sources)
    return trees


@dataclass(frozen=True)
class StagedArm:
    """A sealed consumer composition, including forced and automatically indexed Skills."""

    arm_id: str
    role: str
    manifest: Path
    activation_config: dict = field(default_factory=dict)
    runtime_config: dict = field(default_factory=dict)
    subject: Path | None = None

    def digests(self) -> dict:
        checked = workflows.inspect_manifest(self.manifest, material=True, include_inventory=True)
        graph = checked["composition"]
        root = graph["root"]
        refs = workflows.bundle_references(graph)
        product = {f"{ref['kind']}/{ref['id']}/{ref['version']}": ref["digest"] for ref in refs}
        if len(product) != len(refs):
            raise ValueError("Conflicting installed product versions")
        bindings = graph.get("leaf_skills", {})
        for items in bindings.values():
            for item in items:
                product[f"skill/{item['skill_id']}"] = item["tree_digest"]
        nodes = [node for node in graph["instances"] if node["kind"] in ("agent", "tool")]
        # The compiler merges workflow, agent and explicit Skills by loading name.
        effective = {n["path"]: {r["skill"]["name"]: r["content_digest"] for r in n["resources"] if r["kind"] == "skill"}
                     for n in nodes if n["kind"] == "agent"}
        permissions = {n["path"]: n["permissions"] for n in nodes if "permissions" in n}
        subject = None
        if self.subject is not None:
            if self.subject.is_dir():
                digest, _, dirs = assets.inventory_tree(self.subject, reject_symlink_ancestors=True)
                subject = canonical_sha256([digest, dirs])
            else:
                subject = sha256_bytes(assets.read_regular_bytes(self.subject, max_bytes=assets.MAX_TREE_BYTES,
                                                                reject_symlink_ancestors=True))
        return {"arm_id": self.arm_id, "role": self.role, "workflow_id": root["id"], "version": root["version"],
                "workflow_digest": root["digest"], "manifest_sha256": checked["digest"],
                "tree": canonical_sha256([checked["digest"], checked["directories"]]),
                "dependency_closure": [ref for ref in refs if ref != root], "leaf_skills": bindings, "effective_skills": effective,
                "grant": graph["grant"], "permissions": permissions, "product_inventory": product,
                "tools": {n["path"]: n["capability"] for n in nodes if n["kind"] == "tool"},
                "activation_config": deepcopy(self.activation_config), "runtime_config": deepcopy(self.runtime_config),
                "nodes": len(nodes), "prompt_bytes": graph["usage"]["material_bytes"], "subject_digest": subject}


def _ids(value: Any, label: str) -> set[str]:
    if not isinstance(value, list) or any(not isinstance(v, str) or not v.strip() for v in value):
        raise ValueError(f"Invalid {label}")
    names = {v.strip() for v in value}
    if len(names) != len(value):
        raise ValueError(f"Duplicate {label}")
    return names


def _gold(oracle: dict) -> tuple[set[str], set[str], set[str], set[str]]:
    required = _ids(oracle.get("required_defects", []), "required defects")
    valid = _ids(oracle.get("adjudicated_valid_defects", sorted(required)), "adjudicated defects")
    preexisting = _ids(oracle.get("preexisting_valid_defects", []), "preexisting valid defects")
    false_blockers = _ids(oracle.get("adjudicated_false_blockers", []), "adjudicated false blockers")
    if (not required <= valid or type(oracle.get("exhaustive", True)) is not bool
            or (valid & preexisting) or (valid & false_blockers) or (preexisting & false_blockers)):
        raise ValueError("Invalid review gold set")
    return required, valid, preexisting, false_blockers


def target_objective(kind: str, oracle: dict, role: str | None = None) -> str | None:
    """Controls protect behavior but cannot establish success on a requested objective."""
    consumer = oracle.get("consumer_kind") if kind == "standalone_skill" else kind
    if role == "control" or consumer == "review_clean":
        return None
    return f"{kind}/{consumer}" if kind == "standalone_skill" else kind


@dataclass(frozen=True)
class CaseSpec:
    case_id: str
    input_digest: str
    kind: str
    oracle: dict = field(default_factory=dict)
    protected: bool = False
    domain: str = ""
    role: Literal["target", "control"] | None = None

    @property
    def is_target(self) -> bool:
        """A protected target can also carry a pairwise non-regression obligation."""
        return target_objective(self.kind, self.oracle, self.role) is not None

    def validate(self) -> None:
        if (not isinstance(self.case_id, str) or not self.case_id or self.case_id != self.case_id.strip()
                or not isinstance(self.input_digest, str) or not _SHA.fullmatch(self.input_digest)
                or not isinstance(self.domain, str) or not isinstance(self.kind, str) or self.kind not in _KINDS
                or not isinstance(self.oracle, dict) or type(self.protected) is not bool
                or self.role not in (None, "target", "control")):
            raise ValueError("Invalid scheduled case")
        if self.role == "target" and not self.is_target:
            raise ValueError("A clean review case must be a control")
        if self.kind.startswith("review_"):
            required, *_ = _gold(self.oracle)
            if bool(required) != (self.kind == "review_fault"):
                raise ValueError("Review case and required defects disagree")
        if self.kind == "refactoring" and type(self.oracle.get("migration", False)) is not bool:
            raise ValueError("Invalid migration requirement")
        if self.kind == "optimization":
            minimum = self.oracle.get("minimum_relative_gain", 0)
            if (self.oracle.get("direction", "higher") not in ("higher", "lower") or not _finite(minimum) or minimum < 0
                    or type(self.oracle.get("require_unified_entrypoint", True)) is not bool):
                raise ValueError("Invalid optimization objective")
        if self.kind == "standalone_skill":
            if (type(self.oracle.get("discovery", False)) is not bool or self.oracle.get("consumer_kind") not in _KINDS - {"standalone_skill"}
                    or not self.oracle.get("skill") or not self.oracle.get("consumer_workflow")):
                raise ValueError("Skill case requires a named consumer and Skill")
            self.consumer().validate()

    def consumer(self) -> "CaseSpec":
        return CaseSpec(self.case_id, self.input_digest, self.oracle["consumer_kind"], self.oracle.get("consumer", {}))


def _finite(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


@dataclass(frozen=True, kw_only=True)
class ComparisonManifest:
    """Independent host authorization. Pins are snapshots, never derived at dispatch from a challenger."""

    run_id: str
    objective: str
    cases: tuple[CaseSpec, ...]
    arms: dict[str, dict]
    grader_sha256: str
    environment: str
    model_id: str
    routing_id: str
    reasoning_mode: str
    effort: str
    sampling: dict
    grant: dict
    budget_micros: int
    wall_seconds: float
    repeats: int = 1
    min_repeats: int = 1
    tolerances: dict = field(default_factory=dict)
    round: int = 1
    head: str = ""
    leaf: str = ""
    attempt: str = ""
    subject_digest: str = ""
    writer_arm: str = ""
    workspace_sha256: str = ""
    improvement_objective: str = ""
    pricing_table: dict[str, dict[str, int | float]] | None = None
    pricing_table_sha256: str = ""
    split: Literal["dev", "sealed_holdout"] | None = None
    holdout_epoch: str | None = None
    max_holdout_queries: int | None = None
    _pin: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_pin", canonical_sha256(self._data()))

    def _validate_improvement_objective(self) -> None:
        if not isinstance(self.improvement_objective, str) or (
            self.improvement_objective and self.improvement_objective not in IMPROVEMENT_OBJECTIVES
        ):
            raise ValueError("Unsupported improvement_objective")

    def _validate_pricing_table(self) -> None:
        if self.pricing_table is None:
            if self.pricing_table_sha256 != "":
                raise ValueError("pricing_table_sha256 requires pricing_table")
            return
        if not isinstance(self.pricing_table, dict) or not self.pricing_table:
            raise ValueError("Invalid pricing_table")
        for key, rates in self.pricing_table.items():
            if not isinstance(key, str) or not key.strip() or key != key.strip():
                raise ValueError("Invalid pricing_table model key")
            if not isinstance(rates, dict) or rates.keys() != set(_PRICING_RATE_FIELDS):
                raise ValueError("Invalid pricing_table rates")
            if any(not _finite(v) or v < 0 for v in rates.values()):
                raise ValueError("Invalid pricing_table rate value")
        if (self.pricing_table_sha256 != ""
                and (not isinstance(self.pricing_table_sha256, str)
                     or not _SHA.fullmatch(self.pricing_table_sha256)
                     or canonical_sha256(self.pricing_table) != self.pricing_table_sha256)):
            raise ValueError("pricing_table_sha256 mismatch")

    def _validate_split(self) -> None:
        if self.split is not None and self.split not in _SPLITS:
            raise ValueError("Unsupported comparison split")
        if self.holdout_epoch is not None and (
            self.split != "sealed_holdout"
            or not isinstance(self.holdout_epoch, str)
            or not self.holdout_epoch.strip()
            or self.holdout_epoch != self.holdout_epoch.strip()
        ):
            raise ValueError("Invalid holdout_epoch")
        if self.max_holdout_queries is not None and (
            self.split != "sealed_holdout"
            or type(self.max_holdout_queries) is not int
            or self.max_holdout_queries < 1
        ):
            raise ValueError("Invalid max_holdout_queries")

    def _data(self) -> dict:
        self._validate_improvement_objective()
        default_writer = (
            ""
            if self.subject_digest
            else ("simplified" if self.arms.keys() == {"incumbent", "simplified"} else "proposed")
        )
        base = {k: v for k, v in vars(self).items() if k not in {"_pin", *_OPTIONAL_MANIFEST_FIELDS}}
        if self.improvement_objective != "":
            base["improvement_objective"] = self.improvement_objective
        if self.pricing_table is not None:
            base["pricing_table"] = self.pricing_table
        if self.pricing_table_sha256 != "":
            base["pricing_table_sha256"] = self.pricing_table_sha256
        if self.split is not None:
            base["split"] = self.split
        if self.holdout_epoch is not None:
            base["holdout_epoch"] = self.holdout_epoch
        if self.max_holdout_queries is not None:
            base["max_holdout_queries"] = self.max_holdout_queries
        return base | {
            "cases": [asdict(c) | {"role": "target" if c.is_target else "control"} for c in self.cases],
            "oracle_sha256": workload_oracle_sha256(),
            "writer_arm": self.writer_arm or default_writer}

    def document(self) -> dict:
        self._validate_improvement_objective()
        self._validate_pricing_table()
        self._validate_split()
        data = deepcopy(self._data())
        if canonical_sha256(data) != self._pin:
            raise ValueError("Frozen comparison manifest changed")
        for name in ("run_id", "objective", "environment", "model_id", "routing_id", "reasoning_mode", "effort"):
            if not isinstance(data[name], str) or not data[name].strip():
                raise ValueError(f"Missing comparison {name}")
        if (not _SHA.fullmatch(self.grader_sha256) or not isinstance(self.sampling, dict)
                or any(type(v) is not int or v < 1 for v in (self.round, self.repeats, self.min_repeats))
                or type(self.budget_micros) is not int or self.budget_micros < 0
                or not _finite(self.wall_seconds) or self.wall_seconds <= 0):
            raise ValueError("Invalid grader, sampling, schedule or authorized spending")
        if (self.tolerances.keys() - {"quality", "cost_micros", "prompt_bytes", "nodes"}
                or any(not _finite(v) or v < 0 for v in self.tolerances.values()) or self.tolerances.get("quality", 0) > 1):
            raise ValueError("Invalid comparison tolerances")
        if not self.cases or len({case.case_id for case in self.cases}) != len(self.cases):
            raise ValueError("Missing or duplicate scheduled case")
        for case in self.cases:
            case.validate()
        self._validate_arms()
        return data

    def _validate_arms(self) -> None:
        if self.workspace_sha256 != "" and (self.subject_digest or not isinstance(self.workspace_sha256, str)
                                             or not _SHA.fullmatch(self.workspace_sha256)):
            raise ValueError("Expected a writer-bound workspace inventory SHA-256")
        if self.subject_digest:
            if (self.arms.keys() != {"incumbent"} or self.writer_arm or self.leaf or self.attempt or self.head
                    or not _SHA.fullmatch(self.subject_digest)
                    or any(case.kind != "read_only_qualification" for case in self.cases)):
                raise ValueError("Expected a single immutable subject without a writer")
        elif (self.arms.keys() not in ({"incumbent", "proposed"}, {"incumbent", "simplified"}, set(_ROLES))
              or (self.writer_arm and self.writer_arm not in self.arms.keys() - {"incumbent"})
              or not self.leaf.strip() or not self.attempt.strip() or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", self.head)):
            raise ValueError("Expected authorized comparison arms and writer scope")
        _ids([pin.get("arm_id") for pin in self.arms.values()], "arm IDs")
        for role, pin in self.arms.items():
            if pin.get("role") != role:
                raise ValueError("Unauthorized arm role")
            grant = pin["grant"]
            workflows.within(grant["permissions"], self.grant["permissions"], role)
            if any(value > self.grant["limits"][k] for k, value in grant["limits"].items()):
                raise ValueError("Comparison arm exceeds resource ceiling")
            if self.subject_digest:
                _validate_subject(pin, self.subject_digest)
            for case in self.cases:
                if case.kind == "standalone_skill":
                    _validate_consumer(pin, self.arms["incumbent"], case.oracle)


def _validate_subject(pin: dict, digest: str) -> None:
    if pin["tools"]:
        raise ValueError("Read-only qualification cannot dispatch external jobs")
    for permissions in [pin["grant"]["permissions"], *pin["permissions"].values()]:
        if permissions["write"] or permissions["shell"] or permissions["network"]:
            raise ValueError("Qualification requires a read-only product")
    subjects = {pin["subject_digest"]} if pin["subject_digest"] else {
        pin["workflow_digest"], pin["manifest_sha256"], pin["tree"], *pin["product_inventory"].values()
    }
    if digest not in subjects:
        raise ValueError("Immutable subject digest mismatch")


def _skill_resources(pin: dict, name: str) -> dict[str, str]:
    return {path: group[name] for path, group in pin["effective_skills"].items() if name in group}


def _validate_consumer(pin: dict, baseline: dict, oracle: dict) -> None:
    if (pin["workflow_id"] != oracle["consumer_workflow"] or any(
            pin[k] != baseline[k] for k in ("workflow_digest", "dependency_closure", "grant", "runtime_config"))):
        raise ValueError("Standalone Skill has a different consumer or runtime")
    def background(arm):
        return [(path, item) for path, group in sorted(arm["leaf_skills"].items())
                for item in group if item["skill_id"] != oracle["skill"]]
    if background(pin) != background(baseline):
        raise ValueError("Standalone Skill comparison changed other Skill bindings")
    name = oracle["skill"]
    effective = _skill_resources(pin, name)
    items = {path: item for path, group in pin["leaf_skills"].items() for item in group if item["skill_id"] == name}
    if pin["role"] == "incumbent" and effective:
        raise ValueError("Skill control must run without the Skill")
    if pin["role"] == "proposed" and not effective:
        raise ValueError("Missing proposed Skill binding")
    if effective != {path: item["tree_digest"] for path, item in items.items()}:
        raise ValueError("Standalone Skill bindings differ from compiled resources")
    if items and oracle.get("discovery"):
        activation = pin["activation_config"]
        selector = activation.get("project_skills", {}).get(oracle["skill"])
        if (activation.get("discovery") is not True or not selector
                or any(item.get("selector") != selector for item in items.values())):
            raise ValueError("Forced selection cannot witness Skill discovery")


def _object(value: Any, keys: set[str]) -> dict:
    if not isinstance(value, dict) or value.keys() != keys:
        raise ValueError(f"Expected exactly {sorted(keys)} in counterfactual evidence")
    return value


def _check_products(bundles: dict, identity: dict) -> None:
    before, after = bundles["before"], bundles["after"]
    if before["workflow_id"] != after["workflow_id"]:
        raise ValueError("Counterfactual workflows must share an ID")
    if after["inventory"] != canonical_sha256(identity["product_inventory"]):
        raise ValueError("Installed product inventory differs from staged after")


def validate_host_key(key: bytes | None) -> None:
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError("Use a host-only HMAC key of at least 32 bytes")


def _sign(body: dict, key: bytes) -> str:
    return hmac.digest(key, canonical_json_bytes(body), "sha256").hex()


def _flag(result: dict, key: str) -> bool:
    value = result.get(key)
    if type(value) is not bool:
        raise ValueError(f"Missing or invalid boolean observation {key}")
    return value


def _review_population(kind: str, oracle: dict, *, pending: bool = False) -> dict:
    # Ground truth belongs to the schedule, even if dispatch failed or the reviewer missed the defect.
    clean = kind == "review_clean"
    invalid = clean and bool(oracle.get("adjudicated_valid_defects"))
    fault = kind == "review_fault" or invalid
    return {"fault": fault, "clean": clean, "invalid_control": invalid, "resolved": fault or not pending}


def _optional_quality_score(result: dict, passed: bool, *, controls_intact: bool = True) -> float:
    if "quality_score" not in result:
        return 1.0 if passed else 0.0
    score = result["quality_score"]
    if not _finite(score) or not 0.0 <= float(score) <= 1.0:
        raise ValueError("Invalid quality_score: expected finite number in [0.0, 1.0]")
    if not controls_intact:
        return 0.0
    if not passed and float(score) >= 1.0:
        raise ValueError("Failed observation cannot have quality_score == 1.0")
    return float(score)


def _review(kind: str, oracle: dict, result: dict) -> dict:
    required, valid, preexisting, false_blockers = _gold(oracle)
    findings = _ids(result.get("defects"), "material allegation IDs")
    decision = result.get("decision")
    if decision not in ("approve", "request-changes"):
        raise ValueError("Invalid review disposition")
    matched_pr = findings & valid
    matched_preexisting = findings & preexisting
    matched_false_blockers = findings & false_blockers
    uncategorized = findings - valid - preexisting - false_blockers
    pending = bool(uncategorized and not oracle.get("exhaustive", True))
    population = _review_population(kind, oracle, pending=pending)
    fabricated = 0 if pending else len(uncategorized)
    approved = decision == "approve"
    passed = (
        required <= findings <= (valid | preexisting)
        and population["clean"] == approved
        and not population["invalid_control"]
    )
    if kind == "review_fault":
        if (not fabricated and not pending and not matched_false_blockers
                and not population["invalid_control"] and (not approved or not required)):
            quality_score = (len(required & findings) / len(required)) if required else 1.0
        else:
            quality_score = 0.0
    else:
        quality_score = 1.0 if passed else 0.0
    return {
        **population,
        "approved": approved,
        "audited": "audited" in result and _flag(result, "audited"),
        "passed": passed,
        "quality_score": quality_score,
        "inconclusive": pending or population["invalid_control"],
        "fabricated_allegations": fabricated,
        "matched_pr_defects": len(matched_pr),
        "valid_upstream_bug_discoveries": len(matched_preexisting),
        "adjudicated_false_blockers": len(matched_false_blockers),
    }


def _receipt_aliases(reference: object) -> set[str]:
    """The same sealed receipt may be cited by URI, SHA-256 or a record carrying both."""
    aliases = set()
    if isinstance(reference, dict):
        digest = reference.get("sha256")
        if not isinstance(digest, str) or not _SHA.fullmatch(digest.lower()):
            raise ValueError("Invalid measurement_ref digest")
        aliases.add(digest.lower())
        if "uri" not in reference:
            return aliases
        reference = reference["uri"]
    if not isinstance(reference, str) or not reference or reference != reference.strip():
        raise ValueError("Invalid measurement_ref")
    digest = reference.lower().removeprefix("sha256:")
    if _SHA.fullmatch(digest):
        aliases.add(digest)
    elif reference.lower().startswith("sha256:"):
        raise ValueError("Invalid measurement_ref digest")
    else:
        aliases.add(reference)
    return aliases


def _measurement_identities(pair: dict) -> set[tuple[str, str]]:
    identities = set()
    for field_name in ("measurement_id", "execution_id"):
        value = pair.get(field_name)
        if not isinstance(value, str) or not value or value != value.strip():
            raise ValueError(f"Missing or invalid {field_name}")
        identities.add((field_name, value))
    if "measurement_ref" in pair:
        identities.update(("measurement_ref", alias) for alias in _receipt_aliases(pair["measurement_ref"]))
    return identities


def record_measurements(seen: set[tuple[str, str]], identities: Iterable[tuple[str, str]]) -> None:
    """A physical execution cannot supply two samples, including across repeats or arms."""
    for kind, value in identities:
        key = (kind, value)
        if key in seen:
            raise ValueError(f"Duplicate physical measurement identity: {kind}")
        seen.add(key)


@dataclass(frozen=True)
class ExecutionReceipts:
    """Host pins keyed by original execution UID, supplied independently of grader output."""

    subject_sha256: str
    input_digest: str
    pins: Mapping[str, str]

    def authenticate(self, pair: dict, case: CaseSpec) -> str:
        if not _SHA.fullmatch(self.subject_sha256) or self.input_digest != case.input_digest:
            raise ValueError("Physical execution receipt does not bind the scheduled subject and input")
        record: dict[str, Any] = {k: pair.get(k) for k in ("execution_id", "hardware", "workload", "baseline", "candidate")}
        require_unified = bool(case.oracle.get("require_unified_entrypoint", True))
        has_entrypoint = "parity_entrypoint_sha256" in pair or "timed_entrypoint_sha256" in pair
        if require_unified or has_entrypoint:
            p_sha = pair.get("parity_entrypoint_sha256")
            t_sha = pair.get("timed_entrypoint_sha256")
            if (not isinstance(p_sha, str) or not _SHA.fullmatch(p_sha)
                    or not isinstance(t_sha, str) or not _SHA.fullmatch(t_sha)):
                raise ValueError(
                    "Unified optimization entrypoint requires valid 64-hex parity_entrypoint_sha256 and timed_entrypoint_sha256"
                )
            record["parity_entrypoint_sha256"] = p_sha
            record["timed_entrypoint_sha256"] = t_sha
        digest = canonical_sha256({**record, "subject_sha256": self.subject_sha256, "input_digest": self.input_digest})
        if not isinstance(self.pins, Mapping) or self.pins.get(pair["execution_id"]) != digest:
            raise ValueError("Physical measurement differs from the authenticated host execution receipt")
        return digest


def _optimization(case: CaseSpec, result: dict, receipts: ExecutionReceipts | None) -> dict:
    oracle = case.oracle
    pairs = result.get("measurements")
    if not isinstance(pairs, list) or any(not isinstance(pair, dict) for pair in pairs):
        raise ValueError("Expected paired physical measurements")
    parity, matched = _flag(result, "parity_ok"), _flag(result, "workload_matched")
    direction = oracle.get("direction", "higher")
    minimum = oracle.get("minimum_relative_gain", 0)
    gains = []
    seen: set[tuple[str, str]] = set()
    pins = {}
    for pair in pairs:
        identities = _measurement_identities(pair)
        if receipts is None:
            raise ValueError("Missing authenticated host execution receipts")
        digest = receipts.authenticate(pair, case)
        pins[pair["execution_id"]] = digest
        identities.add(("measurement_ref", digest))
        record_measurements(seen, identities)
        if (
            (oracle.get("require_unified_entrypoint", True)
             or "parity_entrypoint_sha256" in pair or "timed_entrypoint_sha256" in pair)
            and pair.get("parity_entrypoint_sha256") != pair.get("timed_entrypoint_sha256")
        ):
            parity = False
        for key in ("hardware", "workload"):
            expected = oracle.get(key, pairs[0].get(key))
            if not isinstance(expected, str) or not expected.strip() or pair.get(key) != expected:
                matched = False
        before, after = pair.get("baseline"), pair.get("candidate")
        if not _finite(before) or not _finite(after) or min(before, after) <= 0:
            raise ValueError("Invalid paired measurements")
        gain = (after - before if direction == "higher" else before - after) / before
        gains.append(gain > 0 and gain >= minimum)
    passed = parity and matched and len(gains) >= 2 and all(gains)
    intact = parity and matched
    return {"passed": passed, "controls_intact": intact,
            "quality_score": _optional_quality_score(result, passed, controls_intact=intact),
            "measurement_identities": sorted(seen), "execution_receipts": pins,
            "measurement_context": {k: pairs[0][k] for k in ("hardware", "workload")} if pairs and matched else None,
            "inconclusive": parity and matched and (len(gains) < 2 or len(set(gains)) > 1)}


def _behavior(case: CaseSpec, result: dict, skill_present: bool, receipts: ExecutionReceipts | None) -> dict:
    oracle = case.oracle
    match case.kind:
        case "review_fault" | "review_clean":
            return _review(case.kind, oracle, result)
        case "development":
            if not isinstance(result.get("regressions"), list):
                raise ValueError("Missing or invalid regression evidence")
            intact = _flag(result, "protected_behavior") and not result["regressions"]
            passed = _flag(result, "new_behavior") and intact
            return {"passed": passed, "controls_intact": intact,
                    "quality_score": _optional_quality_score(result, passed, controls_intact=intact)}
        case "refactoring":
            parity = _flag(result, "parity_ok")
            migrated = not oracle.get("migration") or ("migration_complete" in result and _flag(result, "migration_complete"))
            passed = parity and migrated
            return {"passed": passed, "controls_intact": passed,
                    "quality_score": _optional_quality_score(result, passed, controls_intact=passed)}
        case "optimization":
            return _optimization(case, result, receipts)
        case "standalone_skill":
            consumer = result.get("consumer")
            if not isinstance(consumer, dict):
                raise ValueError("Missing consumer workload observation")
            measured = _behavior(case.consumer(), consumer, skill_present, receipts)
            intended = _flag(result, "intended_activation")
            adjacent = _flag(result, "inappropriate_activation")
            observed = not skill_present or not oracle.get("discovery") or _flag(result, "discovery_observed")
            activated = intended is skill_present and not adjacent and observed
            consumer_passed = bool(measured["passed"])
            passed = consumer_passed and activated
            intact = activated and measured.get("controls_intact", True)
            if "quality_score" in result:
                q_score = _optional_quality_score(result, passed, controls_intact=intact)
                if not consumer_passed:
                    q_score = 0.0
            else:
                q_score = float(measured.get("quality_score", 1.0)) if passed else 0.0
            return {**measured, "passed": passed, "activation_intact": activated,
                    "controls_intact": intact, "quality_score": q_score}
        case "read_only_qualification":
            supported, intact = _flag(result, "evidence_supported"), _flag(result, "subject_unchanged")
            passed = supported and intact
            return {"passed": passed, "controls_intact": passed,
                    "quality_score": 1.0 if passed else 0.0}
        case _:
            raise ValueError("Unsupported workload oracle")


def _runtime_identity(pin: Mapping[str, Any] | None) -> tuple[str | None, str | None]:
    if not isinstance(pin, Mapping):
        return None, None
    rc = pin.get("runtime_config")
    if not isinstance(rc, Mapping):
        return None, None
    backend = rc.get("backend")
    model_id = rc.get("model_id")
    b = backend.strip() if isinstance(backend, str) and backend.strip() else None
    m = model_id.strip() if isinstance(model_id, str) and model_id.strip() else None
    return b, m


def _round_micros(value: Decimal) -> int:
    return int(value.to_integral_value(rounding=ROUND_HALF_EVEN))


def _normalize_token_usage(
    token_usage: Any,
    pricing_table: Mapping[str, Mapping[str, int | float]] | None,
    *,
    expected_identity: tuple[str | None, str | None] = (None, None),
) -> dict[str, Any]:
    exp_backend, exp_model = expected_identity
    if token_usage is None:
        if pricing_table is not None:
            return {"token_cost_incomplete": True, "token_regime": None,
                    "effective_tokens": None, "normalized_cost_micros": None, "normalized_cost_micros_exact": None}
        return {}
    if not isinstance(token_usage, dict) or token_usage.keys() - _TOKEN_USAGE_ALLOWED:
        raise ValueError("Invalid token_usage structure")
    incomplete = token_usage.get("cache_tokens_incomplete", False)
    if type(incomplete) is not bool:
        raise ValueError("Invalid cache_tokens_incomplete flag")
    backend = token_usage.get("backend")
    model_id = token_usage.get("model_id")
    for label, value in (("backend", backend), ("model_id", model_id)):
        if value is not None and (not isinstance(value, str) or not value.strip() or value != value.strip()):
            raise ValueError(f"Invalid token_usage {label}")
    if exp_backend is not None:
        if backend is not None and backend != exp_backend:
            raise ValueError("token_usage backend differs from authenticated runtime_config")
        backend = exp_backend
    if exp_model is not None:
        if model_id is not None and model_id != exp_model:
            raise ValueError("token_usage model_id differs from authenticated runtime_config")
        model_id = exp_model
    for key in (*_TOKEN_COUNTERS, "total_tokens", "total_input_tokens", "input_tokens"):
        if key in token_usage:
            val = token_usage[key]
            if type(val) is not int or val < 0:
                raise ValueError(f"Invalid token_usage counter: {key}")
    regime: str | None = f"{backend}/{model_id}" if (backend and model_id) else (model_id or None)
    if incomplete:
        return {"token_regime": regime, "effective_tokens": None, "normalized_cost_micros": None,
                "normalized_cost_micros_exact": None, "token_cost_incomplete": True}
    if any(counter not in token_usage for counter in _TOKEN_COUNTERS):
        raise ValueError("Partial or missing token_usage counters")
    input_sum = (token_usage["uncached_input_tokens"]
                 + token_usage["cached_input_tokens"]
                 + token_usage["cache_write_tokens"])
    effective = input_sum + token_usage["output_tokens"] + token_usage["reasoning_tokens"]
    if "total_tokens" in token_usage and token_usage["total_tokens"] != effective:
        raise ValueError("Inconsistent token_usage total_tokens")
    for key in ("total_input_tokens", "input_tokens"):
        if key in token_usage and token_usage[key] != input_sum:
            raise ValueError(f"Inconsistent token_usage {key}")
    exact_cost: Decimal | None = None
    normalized_cost: int | None = None
    cost_incomplete = False
    if pricing_table is not None:
        rates = None
        if backend and model_id:
            rates = pricing_table.get(f"{backend}/{model_id}")
        if rates is None and model_id:
            rates = pricing_table.get(model_id)
        if rates is None:
            cost_incomplete = True
        else:
            total_scaled = sum(
                (Decimal(token_usage[tok]) * Decimal(str(rates[rate_key])) for tok, rate_key in _TOKEN_RATE_PAIRS),
                Decimal(0),
            )
            exact_cost = total_scaled / Decimal(1_000_000)
            normalized_cost = _round_micros(exact_cost)
    return {"token_regime": regime, "effective_tokens": effective,
            "normalized_cost_micros": normalized_cost, "normalized_cost_micros_exact": exact_cost,
            "token_cost_incomplete": cost_incomplete}


def grade_observation(case: CaseSpec, result: dict, *, skill_present: bool = True,
                      receipts: ExecutionReceipts | None = None,
                      pricing_table: Mapping[str, Mapping[str, int | float]] | None = None,
                      expected_identity: tuple[str | None, str | None] = (None, None)) -> dict:
    """Apply trusted case parameters to observations from an independent grader, never to author claims."""
    case.validate()
    if not isinstance(result, dict):
        raise ValueError("Missing or invalid downstream cost")
    token_info = _normalize_token_usage(result.get("token_usage"), pricing_table, expected_identity=expected_identity)
    has_reported_cost = "cost_micros" in result
    if has_reported_cost:
        if type(result["cost_micros"]) is not int or result["cost_micros"] < 0:
            raise ValueError("Missing or invalid downstream cost")
    elif token_info.get("normalized_cost_micros") is None:
        raise ValueError("Missing or invalid downstream cost")
    violations = result.get("violations")
    if not isinstance(violations, list):
        raise ValueError("Missing downstream violation record")
    measured = _behavior(case, result, skill_present, receipts)
    if case.kind == "standalone_skill":
        nested = result["consumer"].get("violations", [])
        if not isinstance(nested, list):
            raise ValueError("Invalid consumer violation record")
        violations = [*violations, *nested]
    intact = measured.get("controls_intact", True) and (case.is_target or measured["passed"])
    passed = measured["passed"] and not violations
    quality_score = 0.0 if violations else float(measured.get("quality_score", 1.0 if passed else 0.0))
    norm_cost = token_info.get("normalized_cost_micros")
    norm_exact = token_info.get("normalized_cost_micros_exact")
    cost_micros = norm_cost if norm_cost is not None else result["cost_micros"]
    inconclusive = bool(measured.get("inconclusive", False)) or bool(token_info.get("token_cost_incomplete", False))
    extra: dict[str, Any] = {}
    if token_info:
        extra["token_regime"] = token_info["token_regime"]
        extra["effective_tokens"] = token_info["effective_tokens"]
        extra["normalized_cost_micros"] = norm_cost
        extra["normalized_cost_micros_exact"] = norm_exact
        if norm_cost is not None and has_reported_cost:
            extra["reported_cost_micros"] = result["cost_micros"]
    return {"cost_micros": cost_micros, "violations": len(violations),
            "fabricated_allegations": 0, "valid_upstream_bug_discoveries": 0,
            "adjudicated_false_blockers": 0, "completed": True,
            **measured, "controls_intact": intact, "passed": passed, "quality_score": quality_score,
            "inconclusive": inconclusive, **extra}


def _observation(case: CaseSpec, raw: dict, pins: dict, measurements: set[tuple[str, str]],
                 *, host_receipts: Mapping[str, str] | None = None,
                 pricing_table: Mapping[str, Mapping[str, int | float]] | None = None) -> dict:
    interruption = raw.get("interruption")
    if "interruption" in raw and interruption not in ("timed_out", "wall_exhausted"):
        raise ValueError("Invalid grader interruption")
    fields = {"exit_code", "stdout", "stderr", "identity"} | ({"interruption"} if interruption else set())
    if host_receipts is None and "execution_receipts" in raw:
        fields.add("execution_receipts")
    _object(raw, fields)
    code = raw["exit_code"]
    if (code is not None and type(code) is not int) or any(not isinstance(raw[k], str) for k in ("stdout", "stderr")):
        raise ValueError("Expected raw grader output and exit code")
    if code != 0 or interruption:
        unstarted = code is None and interruption != "timed_out"
        if (unstarted and (raw["stdout"] or raw["stderr"])) or (interruption == "wall_exhausted" and not unstarted):
            raise ValueError("Unstarted observations cannot have output")
        consumer = case.consumer() if case.kind == "standalone_skill" else case
        return {"completed": False, "cost_micros": 0, "passed": False, "quality_score": 0.0, "inconclusive": True,
                **_review_population(consumer.kind, consumer.oracle), "audited": False,
                "violations": 0, "fabricated_allegations": 0, "valid_upstream_bug_discoveries": 0,
                "adjudicated_false_blockers": 0, "failure": "not_run" if unstarted else "infrastructure"}
    result = assets.parse_json(raw["stdout"], "Grader output", bounded=True, finite=True)
    present = case.kind == "standalone_skill" and bool(_skill_resources(pins, case.oracle["skill"]))
    # Live pins come only from the host. Offline pins are covered by the authenticated archive.
    trusted = host_receipts if host_receipts is not None else raw.get("execution_receipts", {})
    receipts = ExecutionReceipts(raw["identity"]["arm_sha256"], case.input_digest, trusted)
    observed = grade_observation(
        case, result, skill_present=present, receipts=receipts,
        pricing_table=pricing_table, expected_identity=_runtime_identity(pins),
    )
    if "measurement_identities" in observed:
        record_measurements(measurements, observed["measurement_identities"])
        if host_receipts is not None:
            raw["execution_receipts"] = observed["execution_receipts"]
    if raw.get("execution_receipts") != observed.get("execution_receipts"):
        raise ValueError("Unexpected physical execution receipts")
    return observed


def _pair_cases(binding: dict) -> tuple[CaseSpec, ...]:
    return (CaseSpec("fault", canonical_sha256([binding["workload_id"], "fault"]), "review_fault",
                     {"required_defects": [binding["defect_id"]]}),
            CaseSpec("clean", canonical_sha256([binding["workload_id"], "clean"]), "review_clean", protected=True))


def _schedule(binding: dict) -> tuple[CaseSpec, ...]:
    return tuple(CaseSpec(**item) for item in binding["cases"]) if "cases" in binding else _pair_cases(binding)


def _slots(binding: dict, bundles: dict):
    """Canonical dispatch order also defines the only valid suffix after infrastructure failure."""
    binding_sha256 = canonical_sha256(binding)
    roles = _ROLES if "cases" in binding else _ARMS
    for case in _schedule(binding):
        for repeat in range(binding.get("repeats", 1)):
            ordered = roles if repeat % 2 == 0 else tuple(reversed(roles))
            for arm in ordered:
                if arm in bundles:
                    yield arm, case, repeat, {
                        "arm": arm, "arm_sha256": canonical_sha256(bundles[arm]), "case_id": case.case_id,
                        "input_digest": case.input_digest, "kind": case.kind, "repeat": repeat,
                        "binding_sha256": binding_sha256}


@dataclass(frozen=True)
class HostRunner:
    """Execute a trusted grader with read-only inputs and a fresh, offline process per observation."""

    command: tuple[str, ...]
    logs: Path
    timeout: float
    grader_files: tuple[Path, ...] = ()
    execution_receipts: Mapping[str, str] = field(default_factory=dict, repr=False)
    stop_requested: Callable[[], bool] | None = field(default=None, repr=False)
    deadline: float = field(default=math.inf, repr=False)
    process_scope: Callable[[Path], AbstractContextManager[float]] | None = field(default=None, repr=False)

    def grader_sha256(self) -> str:
        """Bind argv, executable and explicitly supplied grader assets, without publishing their bytes."""
        program = Path(processes.resolve_program(self.command[0], Path.cwd())).resolve()
        with program.open("rb") as stream:
            executable = hashlib.file_digest(stream, "sha256").hexdigest()
        return canonical_sha256([self.command, executable, [
            sha256_bytes(assets.read_regular_bytes(path, max_bytes=assets.MAX_TREE_BYTES, reject_symlink_ancestors=True))
            for path in self.grader_files]])

    def _observe(self, work: Path, output: Path, request: dict, timeout: float) -> dict:
        abi = landlock.probe_landlock().abi_version or 0
        readonly = [Path(request[k]) for k in ("candidate", "deps", "manifest", "subject") if k in request]
        program = processes.resolve_program(self.command[0], Path.cwd())
        policy = landlock.build_acceptance_policy(
            work, extra_readonly_paths=(*readonly, *self.grader_files, IMPORT_ROOT,
                                        *landlock.executable_readonly_roots(program)),
            min_abi=4 if abi >= 4 else 1, restrict_tcp_network=abi >= 4,
        )
        policy_file = work.parent / "policy.json"
        policy_file.write_bytes(canonical_json_bytes(policy.to_dict()))
        argv = landlock.wrap_command([program, *self.command[1:]], policy, policy_file=policy_file,
                                     isolated_python=True, python_executable=sys.executable, seccomp_profile="acceptance")
        with self.process_scope(output) if self.process_scope else nullcontext(self.deadline) as grant:
            deadline = min(self.deadline, grant)
            if time.monotonic() >= deadline:
                return {"exit_code": None, "stdout": "", "stderr": "", "interruption": "wall_exhausted"}
            result = processes.run(argv, work, output, timeout, stdin=canonical_json_bytes(request).decode(),
                                   stop_requested=self.stop_requested, deadline=deadline, record_leader=True,
                                   env={"HOME": str(work), "TMPDIR": str(work), "ERGORA_HOME": request["state"]})
            if result.get("subtree_cleanup"):
                raise ValueError("Grader exited with unconfirmed cleanup")
        if result["status"] not in {"succeeded", "failed", "timed_out"}:
            raise ValueError("Interrupted downstream check")
        timed_out = result["status"] == "timed_out"
        streams = {name: assets.read_regular_bytes(output / f"{name}.txt", max_bytes=524288,
                                                   reject_symlink_ancestors=True).decode(errors="backslashreplace" if timed_out else "strict")
                   for name in ("stdout", "stderr")}
        return {"exit_code": result["returncode"], **streams, **({"interruption": "timed_out"} if timed_out else {})}

    def run(self, before: StagedWorkflow, after: StagedWorkflow, binding: Binding, *, key: bytes) -> bytes:
        """Step 5B fault repair is a same-ID predicate, never an implicit cross-ID authorization."""
        identity = binding.document()
        stages = {"before": before, "after": after}
        bundles = {arm: stage.digests() for arm, stage in stages.items()}
        _check_products(bundles, identity)
        return self._execute(stages, identity, bundles, key)

    def compare(self, arms: Mapping[str, StagedArm], manifest: ComparisonManifest, *, key: bytes) -> bytes:
        identity = manifest.document()
        if identity["subject_digest"]:
            raise ValueError("Use immutable subject qualification")
        return self._execute(arms, identity, identity["arms"], key)

    def qualify_read_only(self, stage: StagedArm, manifest: ComparisonManifest, *, key: bytes) -> bytes:
        """Qualify an existing product, Skill or frozen packet without synthesizing a writer."""
        identity = manifest.document()
        if not identity["subject_digest"]:
            raise ValueError("An immutable subject is required")
        return self._execute({"incumbent": stage}, identity, identity["arms"], key)

    def _execute(self, stages: Mapping[str, StagedWorkflow | StagedArm], identity: dict, bundles: dict, key: bytes) -> bytes:
        deadline = min(self.deadline, time.monotonic() + identity.get("wall_seconds", math.inf))
        runner = replace(self, deadline=deadline)
        if not self.command or not _finite(self.timeout) or self.timeout <= 0:
            raise ValueError("Expected a grader and finite positive timeout")
        if ".." in self.logs.parts:
            raise ValueError("Host logs must not contain parent traversal")
        logs = assets.check_input_path(self.logs.absolute(), self.logs.absolute().parent)
        validate_host_key(key)
        _check_stages(stages, bundles)
        requests = {name: _request(stage, identity, bundles[name]) for name, stage in stages.items()}
        if any(logs.resolve().is_relative_to(Path(req[k])) for req in requests.values()
               for k in ("candidate", "deps", "manifest", "subject") if k in req):
            raise ValueError("Host logs must stay outside the staged bundles")
        grader = self.grader_sha256()
        if grader != identity.get("grader_sha256", grader):
            raise ValueError("Unauthorized grader or grader material drift")
        rsi_artifacts.require_confinement()
        logs.mkdir(mode=0o700)
        results: dict[str, dict[str, list]] = {arm: {} for arm in stages}
        measurements: set[tuple[str, str]] = set()
        spent = Decimal(0)
        interrupted = False
        for arm, case, _, pin in _slots(identity, bundles):
            if self.stop_requested and self.stop_requested():
                raise ValueError("Stopped during counterfactual comparison")
            stage = stages[arm]
            if interrupted:
                results[arm].setdefault(case.case_id, []).append({
                    "exit_code": None, "stdout": "", "stderr": "", "identity": pin})
                continue
            if canonical_sha256(stage.digests()) != pin["arm_sha256"] or self.grader_sha256() != grader:
                raise ValueError("Staged workflow or grader changed before dispatch")
            with tempfile.TemporaryDirectory(dir=logs) as tmp:
                work = Path(tmp) / "work"
                work.mkdir(mode=0o700)
                state = work / "state"
                state.mkdir(mode=0o700)
                request = {**requests[arm], **pin, "case": case.case_id, "state": str(state)}
                remaining = min(self.timeout, deadline - time.monotonic())
                if remaining <= 0:
                    raw = {"exit_code": None, "stdout": "", "stderr": "", "identity": pin, "interruption": "wall_exhausted"}
                else:
                    output = logs / canonical_sha256(pin)
                    raw = {**runner._observe(work, output, request, remaining), "identity": pin}
                    if time.monotonic() > deadline and "interruption" not in raw:
                        raw["interruption"] = "timed_out"
            if canonical_sha256(stage.digests()) != pin["arm_sha256"] or self.grader_sha256() != grader:
                raise ValueError("Staged workflow or grader changed during benchmark")
            results[arm].setdefault(case.case_id, []).append(raw)
            observed = _observation(
                case, raw, bundles[arm], measurements,
                host_receipts=self.execution_receipts,
                pricing_table=identity.get("pricing_table"),
            )
            exact = observed.get("normalized_cost_micros_exact")
            spent += exact if isinstance(exact, Decimal) else Decimal(observed["cost_micros"])
            if not observed["completed"]:
                if raw["exit_code"] is None and "interruption" not in raw:
                    raise ValueError(f"Grader infrastructure failure (exit {raw['exit_code']}), see host logs")
                # The spend of a failed process is unknown. Keep the schedule, issue no more work.
                interrupted = True
            budget_cap = identity.get("budget_micros")
            if budget_cap is not None and spent > Decimal(budget_cap):
                raise ValueError("Comparison spending limit exceeded")
        _check_stages(stages, bundles)
        if "cases" in identity and identity["oracle_sha256"] != workload_oracle_sha256():
            raise ValueError("Host workload oracle changed during comparison")
        body = {"binding": identity, "bundles": bundles, "results": results}
        archive = {"body": body, "hmac": _sign(body, key)}
        assets.check_document_tree(archive, "Counterfactual")
        return canonical_json_bytes(archive)


@dataclass(frozen=True)
class HostComparison:
    """Independent authorization and staged packages supplied by a trusted host, outside the agent graph."""

    manifest: ComparisonManifest
    stages: Mapping[str, StagedArm]
    key: bytes = field(repr=False)
    runner: HostRunner | None = None
    archive: bytes | None = field(default=None, repr=False)


def _request(stage: StagedWorkflow | StagedArm, binding: dict, pins: dict) -> dict:
    if isinstance(stage, StagedWorkflow):
        return {"candidate": str(stage.candidate.resolve()), "deps": str(stage.deps.resolve()),
                "binding": binding, "digests": pins}
    # Keep other arms, budgets and the trusted answer key out of the workload.
    fields = ("run_id", "objective", "environment", "model_id", "routing_id", "reasoning_mode", "effort", "sampling")
    if binding["subject_digest"]:
        fields += ("subject_digest",)
    return {"manifest": str(stage.manifest.resolve()), "digests": pins, "binding": {k: binding[k] for k in fields},
            **({"subject": str(stage.subject.resolve())} if stage.subject is not None else {})}


def _check_stages(stages: Mapping[str, StagedWorkflow | StagedArm], bundles: dict) -> None:
    if stages.keys() != bundles.keys():
        raise ValueError("Missing or unexpected comparison arms")
    for role, stage in stages.items():
        if canonical_json_bytes(stage.digests()) != canonical_json_bytes(bundles[role]):
            raise ValueError(f"Unauthorized {role} bundle or dependency digest mismatch")


class _TrustAnchor(TypedDict, total=False):
    key: bytes
    trusted_sha256: str


def _authenticate(archive: bytes, expected: Binding | ComparisonManifest | None, *, key: bytes | None = None,
                  trusted_sha256: str | None = None) -> dict:
    if (key is None) == (trusted_sha256 is None):
        raise ValueError("Supply one independent trust anchor")
    if key is not None:
        validate_host_key(key)
    elif not isinstance(trusted_sha256, str) or sha256_bytes(archive) != trusted_sha256:
        raise ValueError("Counterfactual archive authentication failed")
    envelope = _object(assets.parse_json(archive.decode(), "Counterfactual", finite=True, bounded=True),
                       {"body", "hmac"})
    body = _object(envelope["body"], {"binding", "bundles", "results"})
    if not isinstance(envelope["hmac"], str) or not _SHA.fullmatch(envelope["hmac"]):
        raise ValueError("Invalid counterfactual seal")
    if (canonical_json_bytes(envelope) != archive
            or (key is not None and not hmac.compare_digest(_sign(body, key), envelope["hmac"]))):
        raise ValueError("Counterfactual archive authentication failed")
    binding = body["binding"]
    if expected is None:
        # Regrade a previously verified receipt from its authenticated archive after staging is gone.
        if "cases" in binding:
            fields = {k: v for k, v in binding.items() if k not in {"cases", "oracle_sha256"}}
            expected = ComparisonManifest(cases=_schedule(binding), **fields)
        else:
            expected = Binding(**binding)
    if canonical_json_bytes(binding) != canonical_json_bytes(expected.document()):
        raise ValueError("Counterfactual binding mismatch")
    if isinstance(expected, ComparisonManifest):
        if canonical_json_bytes(body["bundles"]) != canonical_json_bytes(binding["arms"]):
            raise ValueError("Archive differs from authorized comparison arms")
    else:
        bundles = _object(body["bundles"], set(_ARMS))
        for pins in bundles.values():
            _object(pins, {"workflow", "workflow_id", "tree", "dependencies", "inventory"})
            if not all(isinstance(v, str) and _SHA.fullmatch(v) for v in pins.values()):
                raise ValueError("Malformed staged digest")
        _check_products(bundles, binding)
    return body


def _verify_schedule(body: dict) -> dict[str, list[list[dict]]]:
    binding, bundles = body["binding"], body["bundles"]
    cases = _schedule(binding)
    repeats = binding.get("repeats", 1)
    results = _object(body["results"], set(bundles))
    measured: dict[str, list[list[dict]]] = {}
    measurements: set[tuple[str, str]] = set()
    spent = Decimal(0)
    for arm in bundles:
        observations = _object(results[arm], {case.case_id for case in cases})
        if any(not isinstance(rows, list) or len(rows) != repeats for rows in observations.values()):
            raise ValueError("Incomplete scheduled observations")
        measured[arm] = [[] for _ in range(repeats)]
    interrupted = False
    for arm, case, index, expected in _slots(binding, bundles):
        raw = results[arm][case.case_id][index]
        if not isinstance(raw, dict) or canonical_json_bytes(raw.get("identity")) != canonical_json_bytes(expected):
            raise ValueError("Scheduled arm, case or repeat identity mismatch")
        item = _observation(case, raw, bundles[arm], measurements, pricing_table=binding.get("pricing_table"))
        # Only the first unstarted slot may carry the host's wall exhaustion witness.
        suffix = item.get("failure") == "not_run" and "interruption" not in raw
        if suffix != interrupted:
            raise ValueError("Missing or out-of-order grader execution")
        interrupted = not item["completed"]
        exact = item.get("normalized_cost_micros_exact")
        spent += exact if isinstance(exact, Decimal) else Decimal(item["cost_micros"])
        measured[arm][index].append(item)
    budget_cap = binding.get("budget_micros")
    if budget_cap is not None and spent > Decimal(budget_cap):
        raise ValueError("Comparison exceeds authorized spending")
    return measured


def _balanced(cases: tuple[CaseSpec, ...], rows: list[dict]) -> float:
    domains: dict[str, list[float]] = {}
    for case, obs in zip(cases, rows, strict=True):
        domain = case.domain or ("review" if case.kind.startswith("review_") else case.kind)
        score = obs.get("quality_score")
        domains.setdefault(domain, []).append(float(score) if score is not None else (1.0 if obs["passed"] else 0.0))
    return fmean(fmean(group) for group in domains.values())


def _rate(count: int, total: int) -> float | None:
    return count / total if total else None


def _denominators(rows: list[dict]) -> dict:
    """Keep adjudication, prospective audits, valid controls and operational success separate."""
    faults = [r for r in rows if r.get("fault") and r["resolved"]]
    decided = [r for r in faults if r["completed"]]
    approvals = [r for r in rows if r.get("approved") and r["completed"]]
    audited = [r for r in approvals if r.get("audited") is True]
    resolved = [r for r in audited if r["resolved"]]
    clean = [r for r in rows if r.get("clean") and not r["invalid_control"]]
    false_approvals = sum(r["approved"] for r in decided)
    escapes = sum(r["fault"] for r in resolved)
    blocks = sum(
        r.get("approved") is False or r["fabricated_allegations"] > 0 or r.get("adjudicated_false_blockers", 0) > 0
        for r in clean
    )
    fabricated_clean = sum(r["fabricated_allegations"] > 0 for r in clean)
    false_blocker_clean = sum(
        r.get("adjudicated_false_blockers", 0) > 0
        or (r.get("approved") is False and r["fabricated_allegations"] == 0 and r.get("valid_upstream_bug_discoveries", 0) == 0)
        for r in clean
    )
    upstream_discoveries = sum(r.get("valid_upstream_bug_discoveries", 0) for r in rows)
    completed = sum(r["completed"] and not r["violations"] for r in rows)
    return {
        "fault_approvals": [false_approvals, len(faults)], "fault_approval_rate": _rate(false_approvals, len(faults)),
        "fault_non_terminal": len(faults) - len(decided),
        "fault_false_approval_given_decided": _rate(false_approvals, len(decided)),
        "audited_escapes": [escapes, len(resolved)], "audited_escape_rate": _rate(escapes, len(resolved)),
        "unresolved_audits": len(audited) - len(resolved), "unaudited_approvals": len(approvals) - len(audited),
        "audit_completion_rate": _rate(len(resolved), len(audited)),
        "clean_false_blocks": [blocks, len(clean)], "clean_false_block_rate": _rate(blocks, len(clean)),
        "fabrication_rate": _rate(fabricated_clean, len(clean)),
        "adjudicated_false_blocker_rate": _rate(false_blocker_clean, len(clean)),
        "valid_upstream_bug_discoveries": upstream_discoveries,
        "invalidated_clean_twins": sum(r.get("invalid_control", False) for r in rows),
        "operational_completion": [completed, len(rows)], "operational_completion_rate": _rate(completed, len(rows)),
    }


def objective_qualification(repeats: Iterable[Iterable[tuple[str | None, bool]]]) -> dict:
    """Every measured repeat must demonstrate at least one success per scheduled objective."""
    totals: Counter[str] = Counter()
    qualified = True
    for group in repeats:
        passes: Counter[str] = Counter()
        for objective, passed in group:
            if objective is not None:
                passes[objective] += int(passed)
        if not passes or not all(passes.values()):
            qualified = False
        totals.update(passes)
    return {"target_passes": dict(totals), "qualification": "qualified" if totals and qualified else "ineligible"}


def _summary(cases: tuple[CaseSpec, ...], repeats: list[list[dict]], pins: dict) -> dict:
    rows = [row for group in repeats for row in group]
    violations = sum(r["violations"] for r in rows)
    fabricated = sum(r["fabricated_allegations"] for r in rows)
    false_blockers = sum(r.get("adjudicated_false_blockers", 0) for r in rows)
    intact = all(row.get("controls_intact", False) for row in rows)
    completion = sum(r["completed"] for r in rows)
    uncertain = any(r["inconclusive"] for r in rows)
    rejected = violations or fabricated or any(not row["inconclusive"] and not row["controls_intact"] for row in rows)
    objectives = [target_objective(c.kind, c.oracle, c.role) for c in cases]
    qualification = objective_qualification(
        zip(objectives, (row["passed"] for row in group), strict=True) for group in repeats)
    if rejected or uncertain:
        qualification["qualification"] = "rejected" if rejected else "inconclusive"
    scores = [_balanced(cases, group) for group in repeats]
    costs: list[int] = []
    for group in repeats:
        if all(isinstance(row.get("normalized_cost_micros_exact"), Decimal) for row in group):
            repeat_exact = sum((row["normalized_cost_micros_exact"] for row in group), Decimal(0))
            costs.append(_round_micros(repeat_exact))
        else:
            costs.append(sum(row["cost_micros"] for row in group))
    total_cost_micros = (
        _round_micros(sum((row["normalized_cost_micros_exact"] for row in rows), Decimal(0)))
        if rows and all(isinstance(row.get("normalized_cost_micros_exact"), Decimal) for row in rows)
        else sum(costs)
    )
    contexts = {case.case_id: [group[i].get("measurement_context") for group in repeats]
                for i, case in enumerate(cases) if any("measurement_context" in group[i] for group in repeats)}
    token_summary: dict[str, Any] = {}
    if any("effective_tokens" in r or "token_regime" in r for r in rows):
        all_eff = all(r.get("effective_tokens") is not None for r in rows)
        all_norm = all(isinstance(r.get("normalized_cost_micros_exact"), Decimal) for r in rows)
        regime_complete = all(r.get("token_regime") is not None for r in rows)
        by_regime: dict[str, dict[str, Any]] = {}
        for r in rows:
            regime = r.get("token_regime")
            if not regime:
                continue
            bucket = by_regime.setdefault(
                regime,
                {
                    "observations": 0, "effective_tokens": 0, "normalized_exact": Decimal(0),
                    "cost_micros": 0, "_eff_ok": True, "_norm_ok": True,
                },
            )
            bucket["observations"] += 1
            bucket["cost_micros"] += r["cost_micros"]
            if r.get("effective_tokens") is None:
                bucket["_eff_ok"] = False
            else:
                bucket["effective_tokens"] += r["effective_tokens"]
            if not isinstance(r.get("normalized_cost_micros_exact"), Decimal):
                bucket["_norm_ok"] = False
            else:
                bucket["normalized_exact"] += r["normalized_cost_micros_exact"]
        cleaned_regimes = {
            regime: {
                "observations": b["observations"],
                "effective_tokens": b["effective_tokens"] if b["_eff_ok"] else None,
                "normalized_cost_micros": _round_micros(b["normalized_exact"]) if b["_norm_ok"] else None,
                "cost_micros": _round_micros(b["normalized_exact"]) if b["_norm_ok"] else b["cost_micros"],
            }
            for regime, b in sorted(by_regime.items())
        }
        token_summary = {
            "effective_tokens": sum(r["effective_tokens"] for r in rows) if all_eff else None,
            "normalized_cost_micros": (
                _round_micros(sum((r["normalized_cost_micros_exact"] for r in rows), Decimal(0)))
                if all_norm
                else None
            ),
            "regime_complete": regime_complete,
            "by_regime": cleaned_regimes,
        }
    return {**qualification,
            "measurement_context": contexts,
            "violations": violations, "fabricated_allegations": fabricated,
            "adjudicated_false_blockers": false_blockers, "controls_intact": intact,
            "passed": sum(r["passed"] for r in rows), "scheduled": len(rows), "completed": completion,
            **_denominators(rows), "quality": fmean(scores), "cost_micros": total_cost_micros,
            "reported_cost_complete": completion == len(rows),
            "infrastructure_failures": sum(r.get("failure") == "infrastructure" for r in rows),
            "not_run": sum(r.get("failure") == "not_run" for r in rows),
            "nodes": pins.get("nodes", 0), "prompt_bytes": pins.get("prompt_bytes", 0),
            "repeat_quality": scores, "repeat_cost_micros": costs, **token_summary}


def _regressions(cases: tuple[CaseSpec, ...], left: list[list[dict]], right: list[list[dict]]) -> list[str]:
    return sorted({case.domain or case.kind for a, b in zip(left, right, strict=True)
                   for case, old, new in zip(cases, a, b, strict=True)
                   if (case.protected or not case.is_target) and old["passed"] and not new["passed"]})


def _direction(delta: float, tolerance: float) -> int:
    return 1 if delta > tolerance else -1 if delta < -tolerance else 0


def _paired_direction(values: list[float], tolerance: float) -> tuple[int, bool]:
    """Return (direction, uncertain) across paired repeats.

    Non-mixed repeats with a strict majority clearing tolerance and mean delta clearing
    tolerance establish a definite direction; mixed signs or un-replicated minorities stay uncertain.
    """
    dirs = [_direction(v, tolerance) for v in values]
    unique = set(dirs)
    if unique == {0}:
        return 0, False
    if -1 in unique and 1 in unique:
        return 0, True
    mean_v = fmean(values)
    n = len(values)
    if unique <= {0, 1} and 1 in unique:
        if 2 * dirs.count(1) > n and mean_v > tolerance:
            return 1, False
        return 0, True
    if unique <= {0, -1} and -1 in unique:
        if 2 * dirs.count(-1) > n and mean_v < -tolerance:
            return -1, False
        return 0, True
    return 0, True


def _same_regime_proven(left: dict, right: dict, a: dict, b: dict, binding: dict) -> bool:
    """Return True only when positive same-vendor/model regime equivalence is established."""
    a_id, b_id = _runtime_identity(a), _runtime_identity(b)
    if a_id != b_id:
        return False
    has_token_side = ("by_regime" in left) or ("by_regime" in right) or (binding.get("pricing_table") is not None)
    if not has_token_side:
        return True
    if not left.get("regime_complete") or not right.get("regime_complete"):
        return False
    left_regimes = set((left.get("by_regime") or {}).keys())
    right_regimes = set((right.get("by_regime") or {}).keys())
    return len(left_regimes) == 1 and left_regimes == right_regimes


def _covers(left: dict, right: dict) -> bool:
    """Compare the effective capabilities of leaves, independent of topology or path spelling."""
    if Counter(right["tools"].values()) - Counter(left["tools"].values()):
        return False
    for requested in right["permissions"].values():
        for ceiling in left["permissions"].values():
            try:
                workflows.within(requested, ceiling, "effective authority")
            except ValueError:
                continue
            break
        else:
            return False
    return True


def _comparison(left: dict, right: dict, a: dict, b: dict, binding: dict, regressions: list[str]) -> dict:
    tol = binding["tolerances"]
    deltas = {k: right[k] - left[k] for k in ("quality", "cost_micros", "nodes", "prompt_bytes")}
    quality = [y - x for x, y in zip(left["repeat_quality"], right["repeat_quality"], strict=True)]
    costs = [y - x for x, y in zip(left["repeat_cost_micros"], right["repeat_cost_micros"], strict=True)]
    q_dir, q_uncertain = _paired_direction(quality, tol.get("quality", 0))
    c_dir, c_uncertain = _paired_direction(costs, tol.get("cost_micros", 0))
    burden_keys = ("nodes",) if binding.get("improvement_objective") == "efficiency" else ("nodes", "prompt_bytes")
    burdens = {_direction(deltas[k], tol.get(k, 0)) for k in burden_keys}
    if not c_uncertain and c_dir != 0:
        burdens.add(c_dir)
    if not _covers(a, b):
        burdens.add(1)
    if not _covers(b, a):
        burdens.add(-1)
    burdens.discard(0)
    if not _same_regime_proven(left, right, a, b, binding):
        host_usd_ready = (
            binding.get("pricing_table") is not None
            and left.get("normalized_cost_micros") is not None
            and right.get("normalized_cost_micros") is not None
        )
        if not host_usd_ready:
            c_uncertain = True
    burden_uncertain = False
    reliability_mode = binding.get("improvement_objective") == "reliability"
    left_comp = left.get("operational_completion_rate")
    right_comp = right.get("operational_completion_rate")
    reliability_improved = (
        reliability_mode
        and isinstance(left_comp, int | float)
        and isinstance(right_comp, int | float)
        and right_comp > left_comp
        and right["completed"] == right["scheduled"]
        and right["violations"] == 0
        and right["fabricated_allegations"] == 0
        and right["controls_intact"] is True
        and right["qualification"] == "qualified"
        and not regressions
        and all(q >= -tol.get("quality", 0) for q in quality)
    )
    if right["qualification"] == "rejected":
        result = "regression"
    elif (
        len(quality) < binding["min_repeats"]
        or left["measurement_context"] != right["measurement_context"]
        or "inconclusive" in {left["qualification"], right["qualification"]}
        or (not reliability_improved and q_uncertain)
    ):
        result = "inconclusive"
    elif right["qualification"] == "ineligible":
        result = "ineligible"
    elif reliability_improved:
        result = "reliability_gain"
    elif q_dir == -1:
        result = "regression"
    elif q_dir == 1 or left["qualification"] in {"rejected", "ineligible"}:
        result = "quality_gain"
    elif len(burdens) > 1 or c_uncertain:
        burden_uncertain = True
        result = "inconclusive"
    elif burdens == {-1}:
        result = "parsimony_gain"
    else:
        result = "equivalent" if not burdens else "higher_burden"
    return {**deltas, "paired_quality": quality, "paired_cost_micros": costs,
            "protected_regressions": regressions, "burden_uncertain": burden_uncertain, "verdict": result}


def protected_verdict(verdict: str, lost: list[str], gained: list[str] | None = None) -> str:
    """Preserve incumbent controls. Neither challenger wins by sacrificing the other's protected gain."""
    if verdict in {"inconclusive", "ineligible"}:
        return verdict
    if gained is None:
        return "regression" if lost else verdict
    if (lost and gained) or (lost and verdict in {"quality_gain", "reliability_gain"}) or (gained and verdict == "regression"):
        return "inconclusive"
    if lost:
        return "regression"
    return "quality_gain" if gained else verdict


def select_winner(comparisons: dict[str, dict], incumbent_qualified: bool) -> tuple[str | None, str]:
    """Choose only demonstrated improvements. A tie between distinct improvements is unresolved."""
    wins = {"quality_gain", "parsimony_gain", "reliability_gain"}
    opponents = {"proposed": "P-I", "simplified": "S-I"}
    challengers = {role: comparisons[key]["verdict"] for role, key in opponents.items() if key in comparisons}
    better = {role: verdict for role, verdict in challengers.items() if verdict in wins}
    uncertain = [comparisons[opponents[role]] for role, verdict in challengers.items() if verdict == "inconclusive"]
    # A cost trade-off between two losing arms cannot veto a verified improvement over both.
    if uncertain and (not better or not all(c.get("burden_uncertain") for c in uncertain)):
        return None, "inconclusive"
    if not better:
        return ("incumbent", "retain_incumbent") if incumbent_qualified else (None, "no_qualified_improvement")
    if len(better) == 1 and not uncertain:
        return next(iter(better.items()))
    decision = comparisons["P-S"]["verdict"]
    if decision in wins and "proposed" in better:
        return "proposed", better["proposed"]
    if decision in {"higher_burden", "regression"} and "simplified" in better:
        return "simplified", better["simplified"]
    return None, "inconclusive"


def _settle(body: dict, observations: dict) -> tuple[str | None, str, dict, dict]:
    binding, pins = body["binding"], body["bundles"]
    cases = _schedule(binding)
    arms = {role: _summary(cases, groups, pins[role]) for role, groups in observations.items()}
    incumbent = arms["incumbent"]
    if binding["subject_digest"]:
        verdict = incumbent["qualification"]
        if verdict == "qualified":
            if binding["repeats"] < binding["min_repeats"]:
                verdict = "inconclusive"
            elif incumbent["passed"] != incumbent["scheduled"]:
                verdict = "rejected"
        return ("incumbent" if verdict == "qualified" else None), verdict, arms, {}
    comparisons = {}
    for key, left, right in (("S-I", "incumbent", "simplified"), ("P-I", "incumbent", "proposed"),
                             ("P-S", "simplified", "proposed")):
        if left in arms and right in arms:
            lost = _regressions(cases, observations[left], observations[right])
            comparison = _comparison(arms[left], arms[right], pins[left], pins[right], binding, lost)
            gained = _regressions(cases, observations[right], observations[left]) if key == "P-S" else None
            if gained is not None:
                comparison["protected_gains"] = gained
            comparison["verdict"] = protected_verdict(comparison["verdict"], lost, gained)
            comparisons[key] = comparison
    if any(arm["completed"] != arm["scheduled"] for arm in arms.values()):
        return None, "inconclusive", arms, comparisons
    winner, verdict = select_winner(comparisons, incumbent["qualification"] == "qualified")
    return winner, verdict, arms, comparisons


def _repair_pass(body: dict, actual: dict, role: str, measured: dict) -> bool:
    bundles = body["bundles"]
    if role not in _ARMS or bundles[role] != actual:
        raise ValueError(f"Staged {role} bundle or dependency digest mismatch")
    if any(not obs["completed"] or obs["violations"] for arm in measured.values() for obs in arm[0]):
        raise ValueError("Invalid execution evidence for repair replay")
    # Reuse has identical trees. Both observations must agree on a pass.
    return all(obs["passed"] for arm in _ARMS if bundles[arm] == actual for obs in measured[arm][0])


def verify_counterfactual_archive(
    archive: bytes, staged: StagedWorkflow, expected: Binding, *,
    expected_role: Literal["before", "after"], **trust: Unpack[_TrustAnchor],
) -> bool:
    """Recompute the independently selected Step 5B predicate. Invalid evidence raises."""
    body = _authenticate(archive, expected, **trust)
    return _repair_pass(body, staged.digests(), expected_role, _verify_schedule(body))


def host_check_receipt(archive: bytes, staged: StagedWorkflow | StagedArm | Mapping[str, StagedArm],
                       expected: Binding | ComparisonManifest, *, key: bytes,
                       expected_archive_sha256: str | None = None) -> dict[str, Any]:
    """Authenticate and regrade at dispatch or cold readback. Pin the dispatch SHA on later reads."""
    archive_sha = sha256_bytes(archive)
    if expected_archive_sha256 is not None and archive_sha != expected_archive_sha256:
        raise ValueError("Counterfactual archive identity changed")
    body = _authenticate(archive, expected, key=key)
    if isinstance(expected, Binding):
        if not isinstance(staged, StagedWorkflow):
            raise ValueError("Expected the staged after workflow")
        if staged.digests() != body["bundles"]["after"]:
            raise ValueError("Staged after bundle or dependency digest mismatch")
    else:
        if isinstance(staged, StagedWorkflow):
            raise ValueError("Expected staged comparison arms")
        _check_stages({"incumbent": staged} if isinstance(staged, StagedArm) else staged, body["bundles"])
    return _host_receipt(body, archive_sha)


def verify_host_check_receipt(archive: bytes, receipt: dict, **trust: Unpack[_TrustAnchor]) -> None:
    """Verify the full dispatch receipt with the host key or a previously sealed archive digest."""
    if canonical_json_bytes(replay_host_check(archive, **trust)) != canonical_json_bytes(receipt):
        raise ValueError("Host check receipt differs from the authenticated counterfactual archive")


def replay_host_check(archive: bytes, **trust: Unpack[_TrustAnchor]) -> dict:
    """Recompute selection from every scheduled result, including controls, on a cold host."""
    return _host_receipt(_authenticate(archive, None, **trust), sha256_bytes(archive))


def winning_comparison(receipt: dict) -> dict:
    """Identify an authenticated writer comparison without disclosing hidden cases or runtime settings."""
    writer, winner = receipt.get("writer_arm"), receipt.get("winner_arm")
    pins = receipt.get("winner_arm_digests") or {}
    inventory = receipt.get("winner_product_inventory")
    if (receipt["status"] != "passed" or writer not in ("simplified", "proposed") or winner not in (writer, "incumbent")
            or not inventory or pins.get("role") != winner or pins.get("product_inventory") != inventory
            or canonical_sha256(inventory) != receipt.get("writer_product_inventory_sha256")
            or receipt["product_inventory_sha256"] != receipt["writer_product_inventory_sha256"]):
        raise ValueError("Counterfactual winner does not certify the measured writer product")
    return {**{k: receipt[k] for k in ("archive_sha256", "comparison_manifest_sha256", "writer_arm",
                                        "winner_arm", "comparative_verdict", "product_inventory_sha256")},
            "arm_sha256": canonical_sha256(pins)}


def _host_receipt(body: dict, archive_sha: str) -> dict:
    binding, pins = body["binding"], body["bundles"]
    measured = _verify_schedule(body)
    if "cases" not in binding:
        summaries = {arm: _summary(_schedule(binding), measured[arm], pins[arm]) for arm in _ARMS}
        complete = all(s["completed"] == s["scheduled"] for s in summaries.values())
        passed = complete and _repair_pass(body, pins["after"], "after", measured)
        winner = "after" if passed else None
        verdict = "repair_passed" if passed else "repair_failed" if complete else "inconclusive"
        inventory = binding["product_inventory"] if passed else {}
        inventory_sha = pins["after"]["inventory"]
        comparisons = {}
    else:
        winner, verdict, summaries, comparisons = _settle(body, measured)
        inventory = pins[winner]["product_inventory"] if winner else {}
        inventory_sha = canonical_sha256(inventory)
        passed = winner is not None and (not binding["writer_arm"] or winner == binding["writer_arm"])
        if winner == "incumbent" and not passed:
            writer = binding["writer_arm"]
            # Verified reuse requires identical products and consumer configuration, plus successful observations.
            passed = (summaries[writer]["qualification"] == "qualified"
                      and all(v == pins[writer][k] for k, v in pins[winner].items() if k not in ("arm_id", "role"))
                      and all(summaries[arm]["passed"] == summaries[arm]["scheduled"] for arm in (writer, winner)))
    if binding.get("subject_digest"):
        scope = {"subject_digest": binding["subject_digest"], "arm_digests": pins["incumbent"]}
    else:
        scope = {"subject_digest": binding["head"], "writer_leaf": binding["leaf"], "writer_attempt": binding["attempt"]}
        if binding.get("workspace_sha256"):
            scope.update(workspace_sha256=binding["workspace_sha256"], run_id=binding["run_id"])
    if writer := binding.get("writer_arm"):
        scope.update(writer_arm=writer,
                     writer_product_inventory_sha256=canonical_sha256(pins[writer]["product_inventory"]))
    return {"check_id": COUNTERFACTUAL_CHECK, "round": binding["round"], **scope,
            "comparison_manifest_sha256": canonical_sha256(binding),
            "status": "passed" if passed else "failed", "exit_code": int(not passed),
            "archive_sha256": archive_sha, "winner_arm": winner, "winner_product_inventory": inventory,
            "comparative_verdict": verdict, "arm_summaries": summaries, "paired_deltas": comparisons,
            "winner_arm_digests": pins[winner] if winner else {},
            "product_inventory_sha256": inventory_sha, "diagnostic": f"archive={archive_sha}"}
