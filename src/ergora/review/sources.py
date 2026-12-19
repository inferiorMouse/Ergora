"""Read-only native review observations linked to the original local source packet."""

import hashlib
import json
import stat
import tempfile
from pathlib import Path
from typing import Unpack

import ergora.issues.backends as issue_backends
import ergora.review.packets as review_packets
from ergora._paths import DATA_ROOT
from ergora.configuration import validation as contracts
from ergora.definitions.bundles import parse_json
from ergora.issues import identity as issue_sources
from ergora.storage.assets import is_link, publish_directory

_MAX_SOURCE_BYTES = 2_000_000
_SCHEMA = json.loads((DATA_ROOT / "schemas/external-review-source.json").read_text(encoding="utf-8"))
_COVERAGE = {"platform": "repository-and-single-review-observation", "source": "local-exact-Git-objects",
             "comments_and_ci": "not-collected", "checks": "operator-supplied-unverified",
             "execution_authorized": False, "platform_approval": False}


def _repository_id(observation: dict) -> str:
    identity = json.dumps({key: observation[key] for key in ("source", "repository")}, sort_keys=True, separators=(",", ":"))
    return "native-repository-sha256:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _check(source: dict, packet: dict) -> None:
    if "slice" in packet:
        raise ValueError("External review source requires a complete comparison")
    observation = source["observation"]
    contracts.validate(observation, contracts.REVIEW_REQUEST, "Review request observation")
    origin = observation["source"]
    backend = issue_backends.for_binding({"tool": origin["provider"], "project": origin["project"],
                                         "api_url": origin["api_url"]})
    repository = source["repository"]
    identity = {"native_id": repository["native_id"], "node_id": repository.get("node_id"),
                "project": repository["project"]}
    if (issue_sources.tracker_identity(backend.binding) != origin or identity != observation["repository"]
            or repository["project"] != origin["project"]
            or observation["response"]["request_url"] != backend.api_url + backend.review_path(repository, observation["review"]["number"])):
        raise ValueError("External review source differs from its repository or request origin")
    commits = backend.review_commits(observation["review"])
    actual = packet["repository"]
    if (actual["id"] != _repository_id(observation) or actual["comparison"] != "merge-base"
            or any(actual[key] != commits[key] for key in ("base", "head"))
            or (commits["diff_base"] is not None and actual["diff_base"] != commits["diff_base"])):
        raise ValueError("External review source differs from its exact source comparison")


def collect(binding: dict, number: str, repository: Path, **material: Unpack[review_packets.Material]) -> dict:
    """Collect two native GET observations and local objects, never remote diffs or execution."""
    review_packets.check_material(material)
    destination = material["destination"].expanduser().absolute()
    backend = issue_backends.for_binding(binding)
    native_repository = backend.repository()
    observation = backend.read_review_request(native_repository, number)
    commits = backend.review_commits(observation["review"])
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".review-source-", dir=destination.parent) as temporary:
        staged = Path(temporary) / "source"
        staged.mkdir()
        material["destination"] = staged / "material"
        prepared = review_packets.prepare(repository, repository_id=_repository_id(observation),
                                          base=commits["base"], head=commits["head"], **material)
        source = {"schema_version": 1, "kind": "external-source-review", "repository": native_repository,
                  "observation": observation, "packet_sha256": prepared["packet_sha256"], "coverage": dict(_COVERAGE)}
        contracts.validate(source, _SCHEMA, "External review source")
        _check(source, {"repository": prepared["repository"]})
        encoded = (json.dumps(source, sort_keys=True, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(encoded) > _MAX_SOURCE_BYTES:
            raise ValueError("Complete external review observation exceeds 2 MB")
        (staged / "source.json").write_bytes(encoded)
        publish_directory(staged, destination)
    return {"directory": str(destination), **_summary(source, hashlib.sha256(encoded).hexdigest(), prepared)}


def _summary(source: dict, digest: str, packet: dict) -> dict:
    observation = source["observation"]
    return {"source_sha256": digest, "packet_sha256": source["packet_sha256"], "source": observation["source"],
            "test_hygiene": packet["test_hygiene"], "review_number": observation["review"]["number"],
            "repository": packet["repository"], "coverage": source["coverage"]}


def read(directory: Path, *, sha256: str | None = None) -> dict:
    """Verify a saved observation and complete original packet offline; no origin authentication."""
    directory = directory.expanduser().absolute()
    if is_link(directory) or not directory.is_dir() or {path.name for path in directory.iterdir()} != {"source.json", "material"}:
        raise ValueError("External review directory must contain exactly source.json and material")
    path = directory / "source.json"
    if is_link(path) or not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("External review source requires an ordinary file")
    with path.open("rb") as stream:
        encoded = stream.read(_MAX_SOURCE_BYTES + 1)
    if len(encoded) > _MAX_SOURCE_BYTES:
        raise ValueError("Complete external review observation exceeds 2 MB")
    actual = hashlib.sha256(encoded).hexdigest()
    if sha256 is not None and sha256 != actual:
        raise ValueError("External review source differs from expected SHA256")
    source = parse_json(encoded.decode("utf-8"), "external review source")
    contracts.validate(source, _SCHEMA, "External review source")
    material = review_packets.read(directory / "material", sha256=source["packet_sha256"])
    _check(source, material["packet"])
    return {"source_sha256": actual, "source": source, "material": material}


def inspect(directory: Path, *, sha256: str | None = None, full: bool = False) -> dict:
    """Select the outer envelope only. Each reader enforces its exact directory layout."""
    directory = directory.expanduser().absolute()
    if is_link(directory) or not directory.is_dir():
        raise ValueError("Expected a review packet or external source directory")
    if not (directory / "source.json").exists():
        reader = review_packets.read if full else review_packets.verify
        return reader(directory, sha256=sha256)
    bundle = read(directory, sha256=sha256)
    if full:
        return bundle
    material = bundle["material"]
    packet = review_packets.summary(material["packet"], material["packet_sha256"])
    return _summary(bundle["source"], bundle["source_sha256"], packet)
