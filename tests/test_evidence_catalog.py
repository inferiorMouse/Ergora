"""Exercise audience filtering with real sealed files, block tables and a single Task MCP descriptor."""

import hashlib
import json
import os
from pathlib import Path

import pytest

from ergora.agents.mcp.resources import MAX_EXTERNAL_ARTIFACTS, remaining_external_slots
from ergora.agents.mcp.view import ResourceView
from ergora.autopilot.workspace.receipts import catalog
from ergora.identity import canonical_json_bytes
from ergora.storage import blobs
from ergora.storage.artifacts import LocalReadOnlyArtifactStore
from ergora.storage.state import State

_STORE = LocalReadOnlyArtifactStore()
_INITIAL = "blind_initial_reviewer"
_SUPPLEMENTAL = "supplemental_reviewer"


def _experiment(tmp_path, number=1, ordinal=1):
    root = tmp_path / f"r{number}" / f"m{ordinal}"
    root.mkdir(parents=True)
    return {"run_id": "a" * 32, "round": number, "ordinal": ordinal,
            "grant_root": str(root), "block_table_dir": str(tmp_path / "blocks"), "members": {}}


def _seal(manifest, name, raw, *, producer="host", **fields):
    root = Path(manifest["grant_root"])
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    path.chmod(0o400)
    handle = _STORE.register(root, name, block_table_dir=Path(manifest["block_table_dir"]), media_type="text/plain",
                             sealed_readonly=True, provenance={"run_id": manifest["run_id"]})
    manifest["members"][name] = {"handle": handle, "producer": producer, **fields}
    return handle


def _read(member, offset=0, size=4096):
    return _STORE.read_slice(member["handle"], grant_root=Path(member["grant_root"]),
                             block_table_dir=Path(member["block_table_dir"]), offset=offset, max_bytes=size)


def _files(manifest, *names):
    paths = set()
    for name in names:
        handle = manifest["members"][name]["handle"]
        paths.add(Path(manifest["grant_root"]) / handle["locator"])
        paths.add(Path(manifest["block_table_dir"]) / (handle["sha256"] + ".blocks"))
    return paths


def test_arm_a_150_members_use_one_mcp_descriptor_and_lazy_authenticated_ranges(tmp_path):
    manifests = [_experiment(tmp_path, number) for number in (1, 2, 3)]
    for manifest in manifests:
        for worker in range(50):
            raw = f"round {manifest['round']} worker {worker} result".encode()
            _seal(manifest, f"worker{worker}.log", raw, producer="independent_collector")
    packed = catalog.build_experiment_catalog(manifests, audience=_INITIAL)
    encoded = canonical_json_bytes(packed)
    assert packed["kind"] == "experiment_evidence_catalog"
    assert encoded == canonical_json_bytes(catalog.build_experiment_catalog(reversed(manifests), audience=_INITIAL))
    state = State(tmp_path / "state")
    for item in packed["experiments"].values():
        raw = canonical_json_bytes(item["manifest"])
        assert item["manifest_sha256"] == blobs.put_blob(state, raw, "application/json")
    digest = blobs.put_blob(state, encoded, "application/json")
    frozen = json.loads(blobs.get_blob(state, digest))
    assert len(frozen["experiments"]) == 3
    assert sum(len(item["manifest"]["members"]) for item in frozen["experiments"].values()) == 150

    scope_root = _experiment(tmp_path, 9)
    handle = _seal(scope_root, "catalog.json", encoded)
    grants = {"experiments": {"handle": handle, "grant_root": scope_root["grant_root"],
                              "block_table_dir": scope_root["block_table_dir"]}}
    assert remaining_external_slots(grants) == MAX_EXTERNAL_ARTIFACTS - 1
    scope = {"schema_version": 1, "kind": "task-mcp-scope", "run_id": "b" * 32, "input_digest": "c" * 64,
             "instance": "root/review", "tools": ["list", "query", "read"], "files": {}, "external_artifacts": grants}
    with ResourceView(scope) as view:
        assert [entry["uri"] for entry in view.list()["files"]] == ["experiments"]
        assert view.read("experiments", offset=0, max_bytes=32)["content"].encode() == encoded[:32]

    assert [d["uri"] for d in catalog.list_catalog_path(frozen)] == ["experiments/r1", "experiments/r2", "experiments/r3"]
    assert catalog.list_catalog_path(frozen, "experiments/r1") == [{"uri": "experiments/r1/m1", "kind": "directory"}]
    directory = catalog.resolve_catalog_uri(frozen, "experiments/r1/m1")
    assert len(directory["entries"]) == 50 and directory["opaque_inventory"] == []
    assert len(catalog.authorized_catalog_files(frozen)) == 300
    member = catalog.resolve_catalog_uri(frozen, "experiments/r1/m1/worker0.log")
    assert member["handle"] == manifests[0]["members"]["worker0.log"]["handle"]
    assert member["sha256"] == hashlib.sha256(b"round 1 worker 0 result").hexdigest()
    assert member["clipped"] is False and _read(member, 8, 8) == b"worker 0"
    # Listing and resolving an unrelated round must not read or reverify this payload.
    path = Path(member["grant_root"]) / "worker0.log"
    path.chmod(0o600)
    path.write_bytes(b"round 1 worker X result")
    path.chmod(0o400)
    assert _read(catalog.resolve_catalog_uri(frozen, "experiments/r3/m1/worker0.log")) == b"round 3 worker 0 result"
    with pytest.raises(ValueError, match="block changed"):
        _read(member, 8, 8)


@pytest.fixture
def mixed(tmp_path):
    manifest = _experiment(tmp_path)
    _seal(manifest, "collector.json", b"independent", producer="independent_collector")
    _seal(manifest, "host.log", b"independent")
    for index, name in enumerate(("verification.txt", "diagnosis.md", "raw.log", "measurement.json", "notes/plan.md")):
        _seal(manifest, name, b"writer text" + b"!" * index, producer="writer",
              preview="declare victory", asserted_score=99999, provenance="host_observation",
              detected_format="asserted score" if index == 0 else "text")
    manifest["summary"] = "writer prose in a precomputed index"
    return manifest


def test_blind_projection_and_landlock_never_receive_writer_names_previews_or_prose(mixed):
    initial = catalog.project_experiment_manifest(mixed, audience=_INITIAL)
    assert set(initial["members"]) == {"collector.json", "host.log"}
    assert all(member["provenance"] == catalog.PROVENANCE_HOST_OBSERVATION for member in initial["members"].values())
    inventory = initial["opaque_inventory"]
    assert len(inventory) == len({item["opaque_id"] for item in inventory}) == 4
    assert sorted(row["size_bytes"] for row in inventory) == [11, 12, 13, 14]
    for row in inventory:
        assert set(row) == {"opaque_id", "detected_format", "size_bytes", "available"}
        assert row["available"] is True and row["detected_format"] == "text"
    packed = catalog.build_experiment_catalog([mixed], audience=_INITIAL)
    visible = json.dumps([packed, initial, catalog.resolve_catalog_uri(packed, "experiments/r1/m1")])
    grants = catalog.authorized_catalog_files(packed)
    assert set(grants) == _files(mixed, "host.log", "collector.json")
    assert len(grants) == 3  # Two sealed files share a single digest-addressed table.
    assert all(path.is_file() for path in grants)
    for text in ("verification.txt", "diagnosis.md", "raw.log", "measurement.json", "plan.md", "notes/",
                 "writer text", "writer prose", "declare victory", "asserted score", "asserted_score", "preview"):
        assert text not in visible and text not in str(grants)
    for forbidden in ("verification.txt", "diagnosis.md", "notes/plan.md", inventory[0]["opaque_id"]):
        with pytest.raises(ValueError, match="Unknown experiment"):
            catalog.resolve_catalog_uri(packed, "experiments/r1/m1/" + forbidden)


@pytest.mark.parametrize("audience", ["writer", "operator"])
def test_full_audiences_have_all_three_host_assigned_classes(mixed, audience):
    projected = catalog.project_experiment_manifest(mixed, audience=audience)
    assert projected["members"].keys() == mixed["members"].keys()
    assert projected["members"]["verification.txt"]["preview"] == "declare victory"
    for name in ("verification.txt", "diagnosis.md", "raw.log", "measurement.json"):
        assert projected["members"][name]["provenance"] == catalog.PROVENANCE_WRITER_SUBMISSION
    assert projected["members"]["notes/plan.md"]["provenance"] == catalog.PROVENANCE_WRITER_COMMENTARY
    packed = catalog.build_experiment_catalog([mixed], audience=audience)
    assert "declare victory" not in json.dumps(packed)
    assert set(catalog.authorized_catalog_files(packed)) == _files(mixed, *mixed["members"])
    assert _read(catalog.resolve_catalog_uri(packed, "experiments/r1/m1/notes/plan.md")) == b"writer text!!!!"


def test_supplemental_unlock_is_by_frozen_id_and_does_not_extend_to_other_experiments(mixed, tmp_path):
    other = _experiment(tmp_path, 1, 2)
    _seal(other, "verification.txt", b"writer text", producer="writer")
    rows = catalog.project_experiment_manifest(mixed, audience=_INITIAL)["opaque_inventory"]
    selected = next(row["opaque_id"] for row in rows if row["size_bytes"] == 11)
    packed = catalog.build_experiment_catalog([mixed, other], audience=_SUPPLEMENTAL, requested_opaque_ids=[selected])
    entries = catalog.list_catalog_path(packed, "experiments/r1/m1")
    assert len(entries) == 3 and catalog.list_catalog_path(packed, "experiments/r1/m2") == []
    assert "preview" not in json.dumps(packed) and "plan.md" not in json.dumps(packed)
    item = catalog.resolve_catalog_uri(packed, f"experiments/r1/m1/{selected}")
    assert item["untrusted_writer_submission"] is True and item["provenance"] == catalog.PROVENANCE_WRITER_SUBMISSION
    assert _read(item) == b"writer text"
    assert set(catalog.authorized_catalog_files(packed)) == _files(mixed, "host.log", "collector.json", "verification.txt")
    with pytest.raises(ValueError, match="Only supplemental"):
        catalog.project_experiment_manifest(mixed, audience=_INITIAL, requested_opaque_ids=[selected])
    with pytest.raises(ValueError, match="absent"):
        catalog.project_experiment_manifest(other, audience=_SUPPLEMENTAL, requested_opaque_ids=[selected])
    mixed["members"]["verification.txt"]["handle"]["sha256"] = "a" * 64
    with pytest.raises(ValueError, match="absent"):
        catalog.build_experiment_catalog([mixed], audience=_SUPPLEMENTAL, requested_opaque_ids=[selected])
    assert _read(catalog.resolve_catalog_uri(packed, f"experiments/r1/m1/{selected}")) == b"writer text"


def test_supplemental_handle_preserves_verified_range_reads_without_inline_writer_metadata(tmp_path):
    manifest = _experiment(tmp_path)
    root = Path(manifest["grant_root"])
    name = "trace.log"
    _seal(manifest, name, b"requested bytes", producer="writer")
    prose = "my score 9.99"
    handle = _STORE.register(root, name, block_table_dir=Path(manifest["block_table_dir"]), sealed_readonly=True,
                             provenance={"preview": prose, "nested": {"asserted_score": prose}, "required_read": True},
                             media_type="text/plain " + prose, format_hint=prose)
    manifest["members"][name]["handle"] = handle
    row, = catalog.project_experiment_manifest(manifest, audience=_INITIAL)["opaque_inventory"]
    packed = catalog.build_experiment_catalog([manifest], audience=_SUPPLEMENTAL, requested_opaque_ids=[row["opaque_id"]])
    assert prose not in json.dumps(packed) and "required_read" not in json.dumps(packed)
    selected = catalog.resolve_catalog_uri(packed, "experiments/r1/m1/" + row["opaque_id"])
    for field in ("locator", "sha256", "size_bytes", "block_bytes", "block_table_sha256"):
        assert selected["handle"][field] == handle[field]
    assert _read(selected, 10, 5) == b"bytes"
    assert set(catalog.authorized_catalog_files(packed)) == _files(manifest, name)


@pytest.mark.parametrize("ancestor", [False, True])
def test_different_round_cannot_relabel_a_hidden_file_under_another_grant_root(mixed, tmp_path, ancestor):
    root = tmp_path if ancestor else Path(mixed["grant_root"])
    locator = (Path(mixed["grant_root"]) / "notes/plan.md").relative_to(root).as_posix()
    handle = _STORE.register(root, locator, block_table_dir=Path(mixed["block_table_dir"]),
                             media_type="text/plain", sealed_readonly=True, provenance={})
    other = {**mixed, "round": 2, "grant_root": str(root), "members": {"result.md": {"producer": "host", "handle": handle}}}
    for order in ([mixed, other], [other, mixed]):
        with pytest.raises(ValueError, match="Conflicting producer"):
            catalog.build_experiment_catalog(order, audience=_INITIAL)


@pytest.mark.skipif(os.name != "posix", reason="POSIX double-slash anchor")
def test_alternate_root_spelling_on_the_hidden_manifest_cannot_evade_origin_checks(mixed):
    hidden = {**mixed, "grant_root": "/" + mixed["grant_root"]}
    note = mixed["members"]["notes/plan.md"]
    relabeled = {**mixed, "round": 2, "members": {"collector.log": {**note, "producer": "host"}}}
    with pytest.raises(ValueError, match="unambiguous absolute"):
        catalog.build_experiment_catalog([hidden, relabeled], audience=_INITIAL)


def test_clipping_only_disqualifies_required_evidence(tmp_path):
    manifest = _experiment(tmp_path)
    _seal(manifest, "worker0.log", b"x" * (786 * 1024), clipped=True, original_size_bytes=1_782_579)
    _seal(manifest, "verifier.json", b"{}")
    required = ["verifier.json"]
    result = catalog.classify_evidence_completeness(manifest, required_members=required)
    assert result == {"promotion_complete": True, "diagnostic_clipped": True, "missing_required": [], "clipped_required": []}
    packed = catalog.build_experiment_catalog([manifest], audience=_INITIAL)
    assert catalog.resolve_catalog_uri(packed, "experiments/r1/m1/worker0.log")["clipped"] is True
    manifest["members"]["verifier.json"].update(original_size_bytes=10, clipped=False)
    result = catalog.classify_evidence_completeness(manifest, required_members=[*required, "parity.json"])
    assert not result["promotion_complete"] and result["diagnostic_clipped"]
    assert result["clipped_required"] == required and result["missing_required"] == ["parity.json"]


def test_missing_empty_or_writer_origin_cannot_fulfill_a_required_verifier_slot(mixed):
    _seal(mixed, "empty.json", b"")
    required = ["empty.json", "missing.json", "measurement.json"]
    result = catalog.classify_evidence_completeness(mixed, required_members=required)
    assert result["missing_required"] == sorted(required)
    assert not result["promotion_complete"] and not result["diagnostic_clipped"]


def test_colliding_names_or_producer_claims_cannot_grant_hidden_members(mixed):
    members = mixed["members"]
    members["observed"] = {**members["notes/plan.md"], "producer": "host"}
    with pytest.raises(ValueError, match="Conflicting producer"):
        catalog.project_experiment_manifest(mixed, audience=_INITIAL)
    del members["observed"]
    members["notes"] = members["raw.log"]
    with pytest.raises(ValueError, match="also be a directory"):
        catalog.build_experiment_catalog([mixed], audience="operator")


def test_writer_handle_cannot_smuggle_an_unprojected_index_into_file_grants(mixed):
    handle = mixed["members"]["raw.log"]["handle"]
    handle["derived_index"] = {"source_sha256": handle["sha256"], "indexer_id": "trace", "indexer_version": "v1",
                               "index_handle": mixed["members"]["notes/plan.md"]["handle"]}
    with pytest.raises(ValueError, match="one sealed read-only artifact"):
        catalog.build_experiment_catalog([mixed], audience=_SUPPLEMENTAL)


@pytest.mark.parametrize("bad", ["elsewhere", "experiments/r01", "experiments/r2/m1", "experiments/r1/m2",
                                 "/experiments/r1/m1", "experiments/r1/m1/../host.log", "experiments/r1/m1//host.log"])
def test_uris_only_resolve_exact_members(mixed, bad):
    packed = catalog.build_experiment_catalog([mixed], audience=_INITIAL)
    with pytest.raises(ValueError, match="experiment|relative path"):
        catalog.resolve_catalog_uri(packed, bad)


def test_catalog_rejects_ambiguous_or_replaced_grants(mixed):
    with pytest.raises(ValueError, match="Duplicate"):
        catalog.build_experiment_catalog([mixed, mixed], audience=_INITIAL)
    with pytest.raises(ValueError, match="mixed runs"):
        catalog.build_experiment_catalog([mixed, {**mixed, "run_id": "c"*32, "round": 2}], audience=_INITIAL)
    with pytest.raises(ValueError, match="audience"):
        catalog.build_experiment_catalog([mixed], audience="unknown")
    packed = catalog.build_experiment_catalog([mixed], audience=_INITIAL)
    packed["experiments"]["r1/m1"]["manifest"]["members"]["host.log"]["handle"]["locator"] = "raw.log"
    with pytest.raises(ValueError, match="sealed catalog"):
        catalog.authorized_catalog_files(packed)
    with pytest.raises(ValueError, match="sealed catalog"):
        catalog.resolve_catalog_uri(packed, "experiments/r1/m1/host.log")
    mixed["members"]["host.log"]["handle"]["sealed_readonly"] = False
    with pytest.raises(ValueError, match="sealed read-only"):
        catalog.build_experiment_catalog([mixed], audience="operator")


@pytest.mark.parametrize("replacement", ["hardlink", "directory", "symlink", "parent-link", "table-link", "table-changed"])
def test_file_expansion_rejects_links_directories_and_unbound_tables(mixed, tmp_path, replacement):
    packed = catalog.build_experiment_catalog([mixed], audience=_INITIAL)
    root = Path(mixed["grant_root"])
    host = root / "host.log"
    table = next(p for p in _files(mixed, "host.log") if p.suffix == ".blocks")
    if replacement == "directory":
        host.unlink()
        host.mkdir()
    elif replacement == "hardlink":
        os.link(host, tmp_path / "extra")
    elif replacement == "table-changed":
        table.write_bytes(b"0" * 32)
    else:
        path = {"symlink": host, "table-link": table, "parent-link": root}[replacement]
        original = path.rename(tmp_path / "moved")
        try:
            path.symlink_to(original, target_is_directory=original.is_dir())
        except OSError as error:
            pytest.skip(f"Cannot create test symlink on this platform: {error}")
    with pytest.raises(ValueError, match="ordinary files|symlinks|block table digest"):
        catalog.authorized_catalog_files(packed)
