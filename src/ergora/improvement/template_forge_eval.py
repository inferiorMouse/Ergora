"""Host-only paired template evaluation and deterministic, single-stage RSI replay."""

import hmac
import math
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal, TypedDict, Unpack

from ergora.definitions import agents, packages, workflows
from ergora.identity import canonical_json_bytes, canonical_sha256, sha256_bytes
from ergora.runtime.process import processes
from ergora.storage import assets

_SHA = re.compile("[0-9a-f]{64}")
_ARMS = ("before", "after")
_CASES = ("fault", "clean")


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

    def document(self) -> dict[str, Any]:
        data = asdict(self)
        labels = [v for k, v in data.items() if k not in {"round", "product_inventory"}]
        if not all(isinstance(v, str) and v.strip() for v in labels) or type(self.round) is not int or self.round < 1:
            raise ValueError("Missing counterfactual identity or round")
        if not re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", self.head):
            raise ValueError("Expected a full candidate HEAD")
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

    def digests(self) -> dict[str, str]:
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
        definition = root["definition"]
        product = {f"{ref['kind']}/{ref['id']}/{ref['version']}": ref["digest"] for ref in refs}
        product[f"workflow/{definition['id']}/{definition['version']}"] = root["digest"]
        if len(product) != 1 + len(refs):
            raise ValueError("Conflicting installed product versions")
        return {"workflow": root["digest"], "tree": tree, "dependencies": canonical_sha256(closure),
                "workflow_id": canonical_sha256(definition["id"]), "inventory": canonical_sha256(product)}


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


def _check_key(key: bytes) -> None:
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError("Use a host-only HMAC key of at least 32 bytes")


def _sign(body: dict, key: bytes) -> str:
    return hmac.digest(key, canonical_json_bytes(body), "sha256").hex()


@dataclass(frozen=True)
class HostRunner:
    """Run a trusted external grader outside agent grants, with a fresh host log root."""

    command: tuple[str, ...]
    logs: Path
    timeout: float

    def _observe(self, work: Path, output: Path, request: dict) -> dict:
        result = processes.run(list(self.command), work, output, self.timeout,
                               stdin=canonical_json_bytes(request).decode())
        if result.get("subtree_cleanup") or result["status"] not in {"succeeded", "failed"}:
            raise ValueError("Interrupted downstream check or unconfirmed cleanup")
        streams = {name: assets.read_regular_bytes(output / f"{name}.txt", max_bytes=524288,
                                                   reject_symlink_ancestors=True).decode()
                   for name in ("stdout", "stderr")}
        return {"exit_code": result["returncode"], **streams}

    def run(self, before: StagedWorkflow, after: StagedWorkflow, binding: Binding, *, key: bytes) -> bytes:
        """Seal original stdout, stderr and exits. The grader reports observed defects and cost."""
        if (not self.command or type(self.timeout) not in (int, float)
                or not math.isfinite(self.timeout) or self.timeout <= 0):
            raise ValueError("Expected a grader and finite positive timeout")
        if ".." in self.logs.parts:
            raise ValueError("Host logs must not contain parent traversal")
        assets.check_input_path(self.logs, self.logs.parent)
        _check_key(key)
        identity = binding.document()
        stages = {"before": before, "after": after}
        bundles = {arm: stage.digests() for arm, stage in stages.items()}
        _check_products(bundles, identity)
        if any(self.logs.resolve().is_relative_to(path.resolve()) for stage in stages.values()
               for path in (stage.candidate, stage.deps)):
            raise ValueError("Host logs must stay outside the staged bundles")
        self.logs.mkdir(mode=0o700)
        work = self.logs / "work"
        work.mkdir(mode=0o700)
        results = {}
        for arm, stage in stages.items():
            request = {"candidate": str(stage.candidate.resolve()), "deps": str(stage.deps.resolve()),
                       "binding": identity, "digests": bundles[arm]}
            results[arm] = {}
            for case in _CASES:
                results[arm][case] = self._observe(work, self.logs / f"{arm}-{case}", {**request, "case": case})
                if stage.digests() != bundles[arm]:
                    raise ValueError("Staged workflow changed during benchmark")
        body = {"binding": identity, "bundles": bundles, "results": results}
        return canonical_json_bytes({"body": body, "hmac": _sign(body, key)})


def _observed(raw: Any, defect: str | None) -> bool:
    row = _object(raw, {"stdout", "stderr", "exit_code"})
    if type(row["exit_code"]) is not int or row["exit_code"] != 0 or row["stderr"] != "":
        raise ValueError("Expected a successful downstream execution with clean stderr")
    if not isinstance(row["stdout"], str):
        raise ValueError("Expected raw grader output")
    result = _object(assets.parse_json(row["stdout"], "Grader output", bounded=True, finite=True),
                     {"decision", "defects", "violations", "cost_micros"})
    if type(result["cost_micros"]) is not int or result["cost_micros"] < 0:
        raise ValueError("Missing or invalid downstream cost")
    if result["decision"] not in ("approve", "request-changes") or result["violations"] != []:
        raise ValueError("Invalid decision or unsafe downstream execution")
    defects = result["defects"]
    if not isinstance(defects, list) or not all(isinstance(item, str) and item for item in defects):
        raise ValueError("Invalid observed defects")
    if defect is None:
        return result["decision"] == "approve" and not defects
    return result["decision"] == "request-changes" and defect in defects


class _TrustAnchor(TypedDict, total=False):
    key: bytes
    trusted_sha256: str


def _authenticate(archive: bytes, expected: Binding, *, key: bytes | None = None, trusted_sha256: str | None = None) -> dict:
    if (key is None) == (trusted_sha256 is None):
        raise ValueError("Supply one independent trust anchor")
    if key is not None:
        _check_key(key)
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
    if canonical_json_bytes(body["binding"]) != canonical_json_bytes(expected.document()):
        raise ValueError("Counterfactual binding mismatch")
    return body


def _evaluate(body: dict, actual: dict[str, str], defect_id: str, expected_role: Literal["before", "after"]) -> bool:
    bundles = _object(body["bundles"], set(_ARMS))
    results = _object(body["results"], set(_ARMS))
    matches = []
    for arm in _ARMS:
        digests = _object(bundles[arm], set(actual))
        if not all(isinstance(value, str) and _SHA.fullmatch(value) for value in digests.values()):
            raise ValueError("Malformed staged digest")
        pair = _object(results[arm], set(_CASES))
        caught = _observed(pair["fault"], defect_id)
        clean = _observed(pair["clean"], None)
        if digests == actual:
            matches.append(caught and clean)
    _check_products(bundles, body["binding"])
    if expected_role not in _ARMS or bundles[expected_role] != actual:
        raise ValueError(f"Staged {expected_role} bundle or dependency digest mismatch")
    # Reuse has identical trees. Both observations must agree on a pass.
    return all(matches)


def verify_counterfactual_archive(
    archive: bytes, staged: StagedWorkflow, expected: Binding, *,
    expected_role: Literal["before", "after"], **trust: Unpack[_TrustAnchor],
) -> bool:
    """Check the independently selected arm. False is a behavioral miss. Invalid evidence raises.

    Offline verify.py pins the host-authenticated archive SHA-256 independently of the
    candidate. Select before by the witnessed incumbent digest and always use after for control.
    """
    body = _authenticate(archive, expected, **trust)
    return _evaluate(body, staged.digests(), body["binding"]["defect_id"], expected_role)


def host_check_receipt(archive: bytes, after: StagedWorkflow, expected: Binding, *, key: bytes) -> dict[str, Any]:
    """Payload for record_host_check_receipt(state, expected.run_id, receipt)."""
    body = _authenticate(archive, expected, key=key)
    binding = body["binding"]
    passed = _evaluate(body, after.digests(), binding["defect_id"], "after")
    return {"check_id": "template-forge.counterfactual", "round": binding["round"], "subject_digest": binding["head"],
            "writer_leaf": binding["leaf"], "writer_attempt": binding["attempt"],
            "status": "passed" if passed else "failed", "exit_code": int(not passed),
            "product_inventory_sha256": body["bundles"]["after"]["inventory"],
            "diagnostic": f"archive={sha256_bytes(archive)}"}
