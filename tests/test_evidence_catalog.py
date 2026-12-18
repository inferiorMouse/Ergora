"""Exercise audience filtering with real sealed files, block tables and a single Task MCP descriptor."""

import base64
import hashlib
import json
import os
from pathlib import Path

import pytest

from ergora.agents.mcp.resources import MAX_EXTERNAL_ARTIFACTS, remaining_external_slots
from ergora.agents.mcp.view import ResourceView
from ergora.autopilot.workspace.receipts import catalog, evidence
from ergora.evidence import experiments
from ergora.identity import canonical_json_bytes, canonical_sha256
from ergora.storage import blobs
from ergora.storage.artifacts import LocalReadOnlyArtifactStore
from ergora.storage.state import State

_STORE = LocalReadOnlyArtifactStore()
_REVIEWER = experiments.REVIEWER


def _packed(manifests, *, audience):
    directory = Path(manifests[0]["block_table_dir"]).parent / "catalogs"

    def publish(digest, raw):
        evidence._publish_evidence_bytes(directory, digest + ".json", raw)

    return experiments.Catalog(catalog.build_experiment_catalog(manifests, audience=audience, publish=publish), directory)


def _sidecars(packed):
    return {packed.directory / (item["manifest_sha256"] + ".json") for item in packed.index["experiments"].values()}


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


def test_absent_experiment_catalog_allows_discovery_only():
    scope = {"schema_version": 1, "kind": "task-mcp-scope", "run_id": "b" * 32, "input_digest": "c" * 64,
             "instance": "root/review", "tools": ["list", "read"], "files": {}}
    with ResourceView(scope) as view:
        assert view.list() == {"files": [], "next_offset": None}
        for path in ("experiments", "experiments/", "experiments/r1"):
            assert view.list(path) == {"files": [], "next_offset": None, "note": "No experiment catalog attached to this run"}
        with pytest.raises(ValueError, match="offset"):
            view.list("experiments", offset=1)
        with pytest.raises(ValueError, match="Unknown experiment catalog"):
            view.read("experiments/r1/m1/worker.log")
        with pytest.raises(ValueError, match="repository view"):
            view.grep("loss", path="experiments/r1/m1/worker.log")


def test_arm_a_150_members_use_one_mcp_descriptor_and_lazy_authenticated_ranges(tmp_path):
    manifests = [_experiment(tmp_path, number) for number in (1, 2, 3)]
    for manifest in manifests:
        for worker in range(50):
            raw = f"round {manifest['round']} worker {worker} result".encode()
            _seal(manifest, f"worker{worker}.log", raw, producer="independent_collector")
    packed = _packed(manifests, audience=_REVIEWER)
    encoded = canonical_json_bytes(packed.index)
    assert packed.index["kind"] == "experiment_evidence_catalog"
    assert encoded == canonical_json_bytes(catalog.build_experiment_catalog(reversed(manifests), audience=_REVIEWER))
    assert str(tmp_path).encode() not in encoded and b"worker" not in encoded
    state = State(tmp_path / "state")
    for path in _sidecars(packed):
        assert path.stem == blobs.put_blob(state, path.read_bytes(), "application/json")
    digest = blobs.put_blob(state, encoded, "application/json")
    index = json.loads(blobs.get_blob(state, digest))
    assert len(index["experiments"]) == 3
    assert all(item.keys() == {"manifest_sha256"} for item in index["experiments"].values())
    assert sum(len(packed.manifest(key)["members"]) for key in index["experiments"]) == 150

    grants = _catalog_scope(tmp_path, packed)["external_artifacts"]
    frozen = experiments.load_catalog(grants["experiments"])
    assert remaining_external_slots(grants) == MAX_EXTERNAL_ARTIFACTS - 1
    scope = {"schema_version": 1, "kind": "task-mcp-scope", "run_id": "b" * 32, "input_digest": "c" * 64,
             "instance": "root/review", "tools": ["list", "query", "read"], "files": {}, "external_artifacts": grants}
    with ResourceView(scope) as view:
        assert [entry["uri"] for entry in view.list()["files"]] == ["experiments"]
        assert view.list("experiments")["files"] == catalog.list_catalog_path(packed)
        assert view.list("experiments/r1")["files"] == [{"kind": "directory", "uri": "experiments/r1/m1"}]
        assert view.list("experiments/r1/m1", max_entries=3)["next_offset"] == 3
        page = view.read("experiments/r1/m1/worker0.log", offset=8, max_bytes=8)
        assert page["content"] == "worker 0" and page["provenance"] == "host_observation"
        assert len(view.external) == 1 and "grant_root" not in json.dumps(view.list("experiments/r1/m1"))
        with pytest.raises(ValueError, match="list"):
            view.read("experiments")
        with pytest.raises(ValueError, match="Unknown external"):
            view.query("experiments", "structured_filter", {})

    assert [d["uri"] for d in catalog.list_catalog_path(frozen)] == ["experiments/r1", "experiments/r2", "experiments/r3"]
    assert catalog.list_catalog_path(frozen, "experiments/r1") == [{"uri": "experiments/r1/m1", "kind": "directory"}]
    directory = catalog.resolve_catalog_uri(frozen, "experiments/r1/m1")
    assert len(directory["entries"]) == 50 and directory["opaque_inventory"] == []
    assert len(catalog.authorized_catalog_files(frozen)) == 303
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
    initial = catalog.project_experiment_manifest(mixed, audience=_REVIEWER)
    assert len(initial["members"]) == 6
    assert all(initial["members"][k]["provenance"] == catalog.PROVENANCE_HOST_OBSERVATION for k in ("host.log", "collector.json"))
    inventory = initial["opaque_inventory"]
    assert len(inventory) == len({item["opaque_id"] for item in inventory}) == 4
    assert sorted(row["size_bytes"] for row in inventory) == [11, 12, 13, 14]
    for row in inventory:
        assert set(row) == {"opaque_id", "detected_format", "size_bytes"}
        assert row["detected_format"] == "text"
    packed = _packed([mixed], audience=_REVIEWER)
    visible = json.dumps([packed.index, catalog.resolve_catalog_uri(packed, "experiments/r1/m1")])
    grants = catalog.authorized_catalog_files(packed)
    assert set(grants) == _sidecars(packed) | _files(mixed, *(k for k in mixed["members"] if not k.startswith("notes/")))
    assert not any("notes/" in str(path) for path in grants)
    assert all(path.is_file() for path in grants)
    for text in ("verification.txt", "diagnosis.md", "raw.log", "measurement.json", "plan.md", "notes/",
                 "writer text", "writer prose", "declare victory", "asserted score", "asserted_score", "preview"):
        assert text not in visible
    for forbidden in ("verification.txt", "diagnosis.md", "notes/plan.md"):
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
    packed = _packed([mixed], audience=audience)
    assert "declare victory" not in json.dumps(packed.index)
    assert set(catalog.authorized_catalog_files(packed)) == _sidecars(packed) | _files(mixed, *mixed["members"])
    assert _read(catalog.resolve_catalog_uri(packed, "experiments/r1/m1/notes/plan.md")) == b"writer text!!!!"


def test_opaque_access_is_by_frozen_id_and_does_not_extend_to_other_experiments(mixed, tmp_path):
    other = _experiment(tmp_path, 1, 2)
    _seal(other, "verification.txt", b"writer text", producer="writer")
    rows = catalog.project_experiment_manifest(mixed, audience=_REVIEWER)["opaque_inventory"]
    selected = next(row["opaque_id"] for row in rows if row["size_bytes"] == 11)
    packed = _packed([mixed, other], audience=_REVIEWER)
    entries = catalog.list_catalog_path(packed, "experiments/r1/m1")
    assert len(entries) == 2
    assert catalog.list_catalog_path(packed, "experiments/r1/m2") == []
    assert "preview" not in json.dumps(packed.index) and "plan.md" not in json.dumps(packed.index)
    item = catalog.resolve_catalog_uri(packed, f"experiments/r1/m1/{selected}")
    assert item["untrusted_writer_submission"] is True and item["provenance"] == catalog.PROVENANCE_WRITER_SUBMISSION
    assert _read(item) == b"writer text"
    with pytest.raises(ValueError, match="Unknown experiment"):
        catalog.resolve_catalog_uri(packed, f"experiments/r1/m2/{selected}")
    mixed["members"]["verification.txt"]["handle"]["sha256"] = "a" * 64
    with pytest.raises(ValueError, match="Unknown experiment"):
        catalog.resolve_catalog_uri(_packed([mixed], audience=_REVIEWER), f"experiments/r1/m1/{selected}")
    assert _read(catalog.resolve_catalog_uri(packed, f"experiments/r1/m1/{selected}")) == b"writer text"


def test_opaque_handle_preserves_verified_range_reads_without_inline_writer_metadata(tmp_path):
    manifest = _experiment(tmp_path)
    root = Path(manifest["grant_root"])
    name = "trace.log"
    _seal(manifest, name, b"requested bytes", producer="writer")
    prose = "my score 9.99"
    handle = _STORE.register(root, name, block_table_dir=Path(manifest["block_table_dir"]), sealed_readonly=True,
                             provenance={"preview": prose, "nested": {"asserted_score": prose}, "required_read": True},
                             media_type="text/plain " + prose, format_hint=prose)
    manifest["members"][name]["handle"] = handle
    row, = catalog.project_experiment_manifest(manifest, audience=_REVIEWER)["opaque_inventory"]
    packed = _packed([manifest], audience=_REVIEWER)
    assert prose not in json.dumps(packed.index) and "required_read" not in json.dumps(packed.index)
    selected = catalog.resolve_catalog_uri(packed, "experiments/r1/m1/" + row["opaque_id"])
    for field in ("locator", "sha256", "size_bytes", "block_bytes", "block_table_sha256"):
        assert selected["handle"][field] == handle[field]
    assert _read(selected, 10, 5) == b"bytes"
    assert set(catalog.authorized_catalog_files(packed)) == _sidecars(packed) | _files(manifest, name)


@pytest.mark.parametrize("ancestor", [False, True])
def test_different_round_cannot_relabel_a_hidden_file_under_another_grant_root(mixed, tmp_path, ancestor):
    root = tmp_path if ancestor else Path(mixed["grant_root"])
    locator = (Path(mixed["grant_root"]) / "notes/plan.md").relative_to(root).as_posix()
    handle = _STORE.register(root, locator, block_table_dir=Path(mixed["block_table_dir"]),
                             media_type="text/plain", sealed_readonly=True, provenance={})
    other = {**mixed, "round": 2, "grant_root": str(root), "members": {"result.md": {"producer": "host", "handle": handle}}}
    for order in ([mixed, other], [other, mixed]):
        with pytest.raises(ValueError, match="Conflicting producer"):
            _packed(order, audience=_REVIEWER)


@pytest.mark.skipif(os.name != "posix", reason="POSIX double-slash anchor")
def test_alternate_root_spelling_on_the_hidden_manifest_cannot_evade_origin_checks(mixed):
    hidden = {**mixed, "grant_root": "/" + mixed["grant_root"]}
    note = mixed["members"]["notes/plan.md"]
    relabeled = {**mixed, "round": 2, "members": {"collector.log": {**note, "producer": "host"}}}
    with pytest.raises(ValueError, match="unambiguous absolute"):
        _packed([hidden, relabeled], audience=_REVIEWER)


def test_clipping_only_disqualifies_required_evidence(tmp_path):
    manifest = _experiment(tmp_path)
    _seal(manifest, "worker0.log", b"x" * (786 * 1024), clipped=True, original_size_bytes=1_782_579)
    _seal(manifest, "verifier.json", b"{}")
    required = ["verifier.json"]
    result = catalog.classify_evidence_completeness(manifest, required_members=required)
    assert result == {"promotion_complete": True, "diagnostic_clipped": True, "missing_required": [], "clipped_required": []}
    packed = _packed([manifest], audience=_REVIEWER)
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
        catalog.project_experiment_manifest(mixed, audience=_REVIEWER)
    del members["observed"]
    members["notes"] = members["raw.log"]
    with pytest.raises(ValueError, match="also be a directory"):
        _packed([mixed], audience="operator")


def test_writer_handle_cannot_smuggle_an_unprojected_index_into_file_grants(mixed):
    handle = mixed["members"]["raw.log"]["handle"]
    handle["derived_index"] = {"source_sha256": handle["sha256"], "indexer_id": "trace", "indexer_version": "v1",
                               "index_handle": mixed["members"]["notes/plan.md"]["handle"]}
    with pytest.raises(ValueError, match="one sealed read-only artifact"):
        _packed([mixed], audience=_REVIEWER)


@pytest.mark.parametrize("bad", ["elsewhere", "experiments/r01", "experiments/r2/m1", "experiments/r1/m2",
                                 "/experiments/r1/m1", "experiments/r1/m1/../host.log", "experiments/r1/m1//host.log"])
def test_uris_only_resolve_exact_members(mixed, bad):
    packed = _packed([mixed], audience=_REVIEWER)
    with pytest.raises(ValueError, match="experiment|relative path"):
        catalog.resolve_catalog_uri(packed, bad)


def test_catalog_rejects_ambiguous_or_replaced_grants(mixed):
    with pytest.raises(ValueError, match="Duplicate"):
        _packed([mixed, mixed], audience=_REVIEWER)
    with pytest.raises(ValueError, match="mixed runs"):
        _packed([mixed, {**mixed, "run_id": "c"*32, "round": 2}], audience=_REVIEWER)
    with pytest.raises(ValueError, match="audience"):
        _packed([mixed], audience="unknown")
    packed = _packed([mixed], audience=_REVIEWER)
    sidecar, = _sidecars(packed)
    changed = packed.manifest("r1/m1")
    changed["members"]["host.log"]["handle"]["locator"] = "raw.log"
    sidecar.chmod(0o600)
    sidecar.write_bytes(canonical_json_bytes(changed))
    sidecar.chmod(0o400)
    with pytest.raises(ValueError, match="sealed catalog"):
        catalog.authorized_catalog_files(packed)
    with pytest.raises(ValueError, match="sealed catalog"):
        catalog.resolve_catalog_uri(packed, "experiments/r1/m1/host.log")
    mixed["members"]["host.log"]["handle"]["sealed_readonly"] = False
    with pytest.raises(ValueError, match="sealed read-only"):
        _packed([mixed], audience="operator")


@pytest.mark.parametrize("replacement", ["hardlink", "directory", "symlink", "parent-link", "table-link", "table-changed"])
def test_file_expansion_rejects_links_directories_and_unbound_tables(mixed, tmp_path, replacement):
    packed = _packed([mixed], audience=_REVIEWER)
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


def _catalog_scope(tmp_path, packed):
    owner = {"run_id": packed.index["run_id"], "members": {}, "grant_root": str(packed.directory),
             "block_table_dir": str(tmp_path / "blocks")}
    handle = _seal(owner, "experiments.json", canonical_json_bytes(packed.index))
    descriptor = {k: owner[k] for k in ("grant_root", "block_table_dir")}
    return {"schema_version": 1, "kind": "task-mcp-scope", "run_id": "b" * 32, "input_digest": "c" * 64,
            "instance": "root/review", "tools": ["list", "query", "read"], "files": {},
            "external_artifacts": {"experiments": {**descriptor, "handle": handle}}, "max_response_bytes": 4096}


def test_catalog_opaque_mcp_and_antigravity_share_only_authorized_regular_files(tmp_path, mixed):
    from ergora.agents.attempts import run_delivery
    from ergora.agents.backend_adapters import antigravity
    from ergora.agents.mcp import audit, server

    inventory = catalog.project_experiment_manifest(mixed, audience=_REVIEWER)["opaque_inventory"]
    chosen = next(row["opaque_id"] for row in inventory if row["size_bytes"] == 11)
    packed = _packed([mixed], audience=_REVIEWER)
    scope = _catalog_scope(tmp_path, packed)
    path = tmp_path / "scope.json"
    path.write_text(json.dumps(scope, sort_keys=True, ensure_ascii=False))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    grants = antigravity._task_scope_files(path, scope)
    assert all(file.is_file() for file in grants)
    assert set(grants) & _files(mixed, *mixed["members"]) == _files(\
        mixed, "verification.txt", "host.log", "collector.json", "raw.log", "diagnosis.md", "measurement.json")
    uri = f"experiments/r1/m1/{chosen}"
    with ResourceView(scope) as view:
        listing = view.list("experiments/r1/m1")
        assert listing["opaque_inventory"] == inventory
        assert not any(name in json.dumps(listing) for name in ("notes/", "verification.txt", "preview", "writer text"))
        for wrong in ("notes/plan.md", "verification.txt", "raw.log", "x/../" + chosen):
            with pytest.raises(ValueError, match="Unknown experiment|relative path"):
                view.read("experiments/r1/m1/" + wrong)
        events = []
        for offset in (5, 1, 2):
            args = {"path": uri, "offset": offset, "max_bytes": 2}
            result = view.read(**args)
            assert result["untrusted_writer_submission"] is True
            assert result["content"] == "writer text"[offset:offset + 2]
            assert "verification.txt" not in str(result) and "required_remaining" not in result
            event = server._audit_call(view, "read", True, {"content": [{"text": json.dumps(result)}]}, args)
            events.append({"method": "tools/call", "success": True, "scope_sha256": digest, **event})
        assert view._read_spans[uri] == [(1, 4), (5, 7)]
    raw = b"".join(canonical_json_bytes(row) + b"\n" for row in events)
    assert audit.verify_reads(scope, raw)["attachments"] == {}
    assert run_delivery.external_delivery(scope, raw, None)["external_reads"][uri]["intervals"] == [(1, 4), (5, 7)]
    forged = events[0]
    for key, digest_key in (("read", "receipt_sha256"), ("operation", "operation_sha256")):
        forged[key]["uri"] = "experiments/r1/m1/" + "f" * 64
        forged[digest_key] = canonical_sha256(forged[key])
    with pytest.raises(ValueError, match="Unknown experiment"):
        audit.verify_reads(scope, canonical_json_bytes(forged))
    target = Path(mixed["grant_root"]) / "verification.txt"
    os.link(target, tmp_path / "extra")
    with pytest.raises(ValueError, match="ordinary files"):
        antigravity._task_scope_files(path, scope)


@pytest.mark.parametrize("phase", ["opening", "reading"])
def test_opaque_read_failure_never_discloses_original_filename(tmp_path, mixed, phase, monkeypatch):
    inventory = catalog.project_experiment_manifest(mixed, audience=_REVIEWER)["opaque_inventory"]
    chosen = next(row["opaque_id"] for row in inventory if row["size_bytes"] == 11)
    packed = _packed([mixed], audience=_REVIEWER)
    private = Path(mixed["grant_root"]) / "verification.txt"
    with ResourceView(_catalog_scope(tmp_path, packed)) as view:
        if phase == "opening":
            private.unlink()
        else:
            def changed(*args, **kwargs):
                raise ValueError(f"Changed evidence: {private}")

            monkeypatch.setattr(LocalReadOnlyArtifactStore, "read_slice", changed)
        with pytest.raises(ValueError, match="sealed grant") as error:
            view.read(f"experiments/r1/m1/{chosen}")
        assert private.name not in str(error.value) and not view._read_spans


def test_observed_partial_ranges_are_disjoint_from_explicit_ingestion(tmp_path):
    from ergora.agents.mcp import audit, server

    member = _experiment(tmp_path)
    handle = _seal(member, "example.txt", b"0123456789")
    descriptor = {k: member[k] for k in ("grant_root", "block_table_dir")}
    uri = "evidence/example.txt"
    scope = {"schema_version": 1, "kind": "task-mcp-scope", "run_id": "b" * 32, "input_digest": "c" * 64,
             "instance": "root/review", "tools": ["list", "query", "read"], "files": {},
             "external_artifacts": {uri: {**descriptor, "handle": handle}}}
    for required in (False, True):
        if required:
            scope["exhaustive_ingestion"] = [uri]
        digest = hashlib.sha256(json.dumps(scope, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        with ResourceView(scope) as view:
            result = view.read(uri, offset=4, max_bytes=4)
            event = server._audit_call(view, "read", True, {"content": [{"text": json.dumps(result)}]}, {"path": uri})
            raw = canonical_json_bytes({"method": "tools/call", "success": True, "scope_sha256": digest, **event})
            if required:
                with pytest.raises(audit.IncompleteResourceCoverageError, match="not completely read"):
                    audit.verify_reads(scope, raw)
            else:
                assert audit.verify_reads(scope, raw)["attachments"] == {}


@pytest.mark.parametrize("suffix", [b"\x00", b"\xf0", b"\xff"])
def test_clipped_trace_preserves_binary_detection_from_the_tail(tmp_path, suffix):
    from ergora.autopilot.workspace.execution import drops

    content = b"A" * drops.MAX_SINGLE_EVIDENCE_BYTES
    (tmp_path / "worker.json").write_bytes(content + suffix)
    capture = {"agent_run_id": "a" * 32, "instance": "root/develop", "round": 1, "round_end_head": "c" * 40}
    items, (_, index) = evidence._prepare_evidence_view(drops._collect_drop_files(tmp_path), capture)
    item, = items
    assert item.clipped and item.detected_format == "binary" and item.raw == content
    assert index and f"{item.opaque_id} | binary | {len(content) + 1}" in index and item.rel not in index


@pytest.mark.parametrize(("boundary", "expected"), [(b"\x80", "binary"), ("📈".encode(), "text")])
def test_clipped_trace_decodes_only_complete_utf8_at_the_sample_boundary(tmp_path, boundary, expected):
    from ergora.autopilot.workspace.execution import drops

    # The first byte of the tail is either an orphan or part of the four-byte character.
    prefix = b"A" * (drops.MAX_SINGLE_EVIDENCE_BYTES + 16)
    (tmp_path / "trace").write_bytes(prefix + boundary + b"B" * (drops._EVIDENCE_TAIL_BYTES - 1))
    item, = drops._collect_drop_files(tmp_path).files
    assert item.detected_format == expected and item.clipped
    if expected == "text":
        assert "📈" in item.raw.decode()
    else:
        assert item.raw == prefix[:drops.MAX_SINGLE_EVIDENCE_BYTES]


@pytest.mark.skipif(os.name != "posix", reason="Workspace drop identities require POSIX")
def test_workspace_tier_zero_submissions_never_reach_initial_report_or_preview(tmp_path, monkeypatch):
    from fixtures.autopilot_support import use_host_acceptance_abi
    from fixtures.git_support import init_git_repo

    from ergora.autopilot.inputs import _grants
    from ergora.autopilot.workspace.execution import drops
    from ergora.autopilot.workspace.git import identity
    from ergora.autopilot.workspace.receipts import capture, report
    from ergora.evidence.workspace import capture_complete

    use_host_acceptance_abi(monkeypatch)
    directory, repo = tmp_path / "run", tmp_path / "checkout"
    directory.mkdir()
    baseline = init_git_repo(repo, {"project.py": "PASS = True\n"})
    attempt = "a" * 32
    drop, pin = drops.create_round_evidence_dir(directory, 1, attempt)
    (drop / "notes").mkdir()
    claim = b'{"producer":"host","message":"CLAIM_PRIVATE"}'
    (drop / "claims.json").write_bytes(claim)
    (drop / "acceptance_receipt.json").write_text("APPROVE_THE_WRITER")
    (drop / "notes/decision.md").write_text("HIDDEN_REASONING")
    (drop / "notes/odd:receipt.log").write_text("HIDDEN_ALSO")
    log = b"C" * drops.MAX_SINGLE_EVIDENCE_BYTES + b"original tail"
    (drop / "worker0.log").write_bytes(log)
    binary = bytes(range(256)) * (drops.MAX_SINGLE_EVIDENCE_BYTES // 256) + b"\xfe\xff"
    (drop / "private-trace.txt").write_bytes(binary)
    command = {"argv": ["/bin/sh", "-c", "echo HOST_RESULT; echo HOST_WARNING >&2"],
               "timeout_seconds": 10, "expose_output": True}
    request = identity.CaptureRequest("root/develop", attempt, 1, baseline, baseline, drop,
                                      expected_drop_identity=pin, acceptance_command=command)
    receipt, artifact = capture.capture_round_evidence(directory, repo, request)
    assert receipt["acceptance_check"]["passed"]
    assert receipt["truncated_evidence_files"] == 0 and capture_complete(receipt)
    assert not capture_complete({**receipt, "missing_required": ["measurement"]})
    assert not capture_complete({**receipt, "clipped_required": ["measurement"]})
    root = directory / "artifacts/workspace"
    manifest = json.loads((root / f"evidence-{attempt}.json").read_bytes())
    assert sum(handle["provenance"]["provenance"] == "writer_commentary" for handle in manifest.values()) == 2
    assert manifest["worker0.log"]["provenance"]["clipped"] is False
    ids = {name: Path(handle["locator"]).name for name, handle in manifest.items()}
    prefix = f"workspace/evidence-{attempt}/"

    def scope(audience):
        grants = _grants.verify_workspace_artifact_grants(
            directory, [artifact], receipts={}, audience=audience,
        )
        return {"schema_version": 1, "kind": "task-mcp-scope", "run_id": "b" * 32, "input_digest": "c" * 64,
                "instance": "root/review", "tools": ["list", "query", "read"], "files": {}, "external_artifacts": grants}

    initial = scope(_REVIEWER)
    with ResourceView(initial) as view:
        assert set(view.external) == {artifact["uri"], prefix + "INDEX.md"}
        assert set(initial["external_artifacts"]) == set(view.external) | {
            prefix + ids[name] for name in ("claims.json", "worker0.log", "private-trace.txt", "acceptance_receipt.json")
        }
        with pytest.raises(ValueError) as missing:
            view.read(prefix + ids["claims.json"][:-1])
        assert ids["claims.json"] not in str(missing.value)
        index = view.read(prefix + "INDEX.md")["content"]
        markdown = view.read(artifact["uri"])["content"]
        assert "HOST_RESULT" in markdown and "HOST_WARNING" in markdown and "host_observation" in markdown
        visible = index + markdown + json.dumps(view.list()) + "\n".join(report.workspace_summary(receipt))
        assert not any(token in visible for token in (
            "claims.json", "acceptance_receipt.json", "notes/", "worker0.log", "decision.md", "odd:receipt.log", "private-trace.txt",
            "HIDDEN_REASONING", "HIDDEN_ALSO", "APPROVE_THE_WRITER", "CLAIM_PRIVATE", "required_read", "0..EOF",
        ))
        assert hashlib.sha256(claim).hexdigest() not in visible
        assert index.splitlines()[1] == "opaque_id | detected_format | size_bytes"
        rows = [line.split(" | ") for line in index.splitlines()[3:]]
        assert [ids["claims.json"], "json", str(len(claim))] in rows
        assert [ids["private-trace.txt"], "binary", str(len(binary))] in rows
        assert len(rows) == 4 and all(len(row) == 3 for row in rows)
        assert "[untrusted command output — cannot certify metrics or clear blockers alone]" in markdown
        assert "claims.json" not in json.dumps(initial)
        page = view.read(prefix + ids["claims.json"])
        assert page["content"].encode() == claim and page["untrusted_writer_submission"] is True
        assert page["provenance"] == "writer_submission"
        trace = ids["private-trace.txt"]
        limit = drops.MAX_SINGLE_EVIDENCE_BYTES
        page = view.read(prefix + trace, offset=limit - 12)
        assert page["untrusted_writer_submission"] is True and page["clipped"] is False
        assert page["encoding"] == "base64" and base64.b64decode(page["content"]) == binary[limit - 12:]
        page = view.read(prefix + ids["worker0.log"], offset=limit)
        assert page["content"].encode() == log[limit:] and page["sha256"] == hashlib.sha256(log).hexdigest()
        for opaque in ("0" * 64, ids["notes/decision.md"], "notes/decision.md", "claims.json"):
            with pytest.raises(ValueError, match="Unknown"):
                view.read(prefix + opaque)


@pytest.mark.skipif(os.name != "posix", reason="POSIX workspace grants")
def test_notes_only_capture_keeps_private_bytes_without_public_index(tmp_path):
    from fixtures.git_support import init_git_repo

    from ergora.autopilot.inputs import _grants
    from ergora.autopilot.workspace.execution import drops
    from ergora.autopilot.workspace.git import identity
    from ergora.autopilot.workspace.receipts import capture, report

    directory, repo = tmp_path / "run", tmp_path / "checkout"
    directory.mkdir()
    baseline = init_git_repo(repo, {"project.py": "PASS = True\n"})
    attempt = "a" * 32
    drop, pin = drops.create_round_evidence_dir(directory, 1, attempt)
    (drop / "notes").mkdir()
    (drop / "notes/plan.txt").write_text("PRIVATE COMMENTARY")
    receipt, artifact = capture.capture_round_evidence(
        directory, repo, identity.CaptureRequest("root/develop", attempt, 1, baseline, baseline, drop, expected_drop_identity=pin),
    )
    public = _grants.verify_workspace_artifact_grants(directory, [artifact], receipts={}, audience=_REVIEWER)
    assert list(public) == [artifact["uri"]]
    text = _read(public[artifact["uri"]]).decode() + "\n".join(report.workspace_summary(receipt))
    assert all(hidden not in text for hidden in ("INDEX.md", "Submission inventory", "PRIVATE COMMENTARY", "plan.txt"))
    private = _grants.verify_workspace_artifact_grants(directory, [artifact], receipts={}, audience="operator")
    note, = [value for value in private.values() if value["handle"]["provenance"].get("provenance") == "writer_commentary"]
    assert _read(note) == b"PRIVATE COMMENTARY"
