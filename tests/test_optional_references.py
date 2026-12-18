"""Contract and fail-closed security tests for Skill optional_references progressive disclosure."""

import asyncio
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest
from fixtures.git_support import init_git_repo

import ergora.agents.mcp.audit as mcp_audit
import ergora.agents.mcp.resources as mcp_resources
import ergora.agents.mcp.scope as mcp_scope
import ergora.agents.mcp.server as task_mcp
import ergora.agents.mcp.view as mcp_view
from ergora.agents.attempts import run_delivery
from ergora.autopilot.attempts import _agent_receipts
from ergora.autopilot.coordination import engine, observer_input
from ergora.configuration import projects
from ergora.configuration import validation as contracts
from ergora.definitions import skills, workflows
from ergora.evidence import agent_sources, mcp_cleanup
from ergora.improvement import eval_ledger, retrospectives
from ergora.operations import experience
from ergora.storage.assets import canonical_sha256
from ergora.storage.state import State, now

requires_task_mcp = pytest.mark.skipif(
    sys.platform != "linux" or importlib.util.find_spec("mcp") is None, reason="Native Task MCP requires Linux or WSL2 and the MCP SDK",
)


def _write_skill(directory: Path, name: str, *, optional_refs: list[str] | None = None,
                 extra_files: dict[str, bytes] | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    header = [f"name: {name}", "description: Test skill for optional reference disclosure."]
    if optional_refs is not None:
        header.append("optional_references:")
        header.extend(f"  - {item}" for item in optional_refs)
    (directory / "SKILL.md").write_text("---\n" + "\n".join(header) + "\n---\n\n# Body\n\nCore rule.\n", encoding="utf-8")
    for rel, content in (extra_files or {}).items():
        target = directory / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return directory


def _read_event(run_id: str, uri: str, sha: str, size: int, offset: int, length: int, output_sha: str) -> dict:
    op = {
        "attempt": run_id, "commit": None, "tool": "read", "success": True,
        "uri": uri, "offset": offset, "arguments_sha256": "0" * 64, "output_sha256": output_sha,
    }
    return {
        "method": "tools/call", "success": True, "tool": "read",
        "operation": op, "operation_sha256": canonical_sha256(op),
        "read": {"uri": uri, "sha256": sha, "size": size, "offset": offset, "bytes": length},
    }


def _audit_bytes(scope_doc: dict, events: list[dict]) -> bytes:
    scope_sha = hashlib.sha256(json.dumps(scope_doc, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    return ("\n".join(json.dumps({**event, "scope_sha256": scope_sha}) for event in events) + "\n").encode("utf-8")


def test_observational_coverage_separates_server_native_and_overlapping_spans():
    aid, uri, sha = "1" * 32, "evidence/report", "a" * 64
    scope = {"run_id": aid, "tools": ["list", "read"], "files": {uri: {"sha256": sha, "size": 12}}}
    reads = [_read_event(aid, uri, sha, 12, start, end - start, digest * 64)
             for start, end, digest in [(6, 10, "b"), (0, 4, "c"), (2, 8, "d"), (0, 4, "c"), (12, 12, "e")]]
    raw = _audit_bytes(scope, [*reads, {"method": "tools/call", "tool": "list", "success": True},
                               {"method": "tools/call", "tool": "read", "success": False}, {"event": "audit_capacity"}])
    assert mcp_audit.tool_bytes(raw) == {"tool_output_bytes": 18, "repeated_read_bytes": 8}
    server = mcp_audit.summarize_read_coverage(scope, raw)
    assert server["audit_capacity_reached"] and server["tool_counts"] == {"list": 1, "read": 5}
    assert server["delivery_basis"] == "server_audit_only" and server["native_matched_covered_bytes"] is None
    assert server["server_issued_covered_bytes"] == 10 and server["repeated_read_bytes"] == 8
    assert server["resources"][uri]["spans"] == [[0, 10]] and server["missing_bytes"] == 2
    absent = mcp_audit.summarize_read_coverage(scope, raw, delivered_output_digests=frozenset())
    assert absent["delivery_basis"] == "uncorroborated_server_reads" and absent["native_matched_covered_bytes"] == 0
    assert absent["resources"][uri]["uncorroborated_server_spans"] == [[0, 10]]
    assert absent["resources"][uri]["unread_spans"] == [[0, 12]] and absent["missing_bytes"] == 12
    matched = mcp_audit.summarize_read_coverage(scope, raw, delivered_output_digests=frozenset({"b" * 64, "c" * 64}))
    row = matched["resources"][uri]
    assert row["kind"] == "attachment" and row["spans"] == [[0, 4], [6, 10]]
    assert row["uncorroborated_server_spans"] == [[4, 6]] and row["unread_spans"] == [[4, 6], [10, 12]]
    assert matched["native_matched_covered_bytes"] == 8 and matched["missing_bytes"] == 4
    with pytest.raises(ValueError, match="different task scope"):
        mcp_audit.summarize_read_coverage({**scope, "run_id": "9" * 32}, raw)
    with pytest.raises(ValueError, match="fixed scope"):
        mcp_audit.summarize_read_coverage(scope, _audit_bytes(scope, [_read_event(aid, uri, sha, 12, 11, 2, "a" * 64)]))
    readiness_only = [{"method": "tools/call", "tool": "read", "success": True}]
    assert mcp_audit.summarize_read_coverage(scope, _audit_bytes(scope, readiness_only))["tool_counts"] == {}
    with pytest.raises(ValueError, match="fixed scope"):
        mcp_audit.summarize_read_coverage(scope, _audit_bytes(scope, [{"method": "tools/call", "tool": "grep", "success": True}]))


def test_coverage_coalesces_only_unread_tail_and_keeps_exact_totals():
    aid, uri, sha = "2" * 32, "log", "d" * 64
    scope = {"run_id": aid, "tools": ["list", "read"], "files": {uri: {"sha256": sha, "size": 50}}}
    raw = _audit_bytes(scope, [_read_event(aid, uri, sha, 50, i, 1, "a" * 64) for i in range(1, 50, 2)])
    summary = mcp_audit.summarize_read_coverage(scope, raw, delivered_output_digests=frozenset({"a" * 64}))
    row = summary["resources"][uri]
    assert row["delivery_basis"] == "native_output_matched"
    assert len(row["spans"]) == row["missing_bytes"] == row["native_matched_covered_bytes"] == 25
    assert len(row["unread_spans"]) == 16 and row["unread_tail_coalesced"]
    assert row["unread_spans"][-1] == [30, 49] and not row["uncorroborated_server_spans"]


@pytest.mark.parametrize("bad_value", [
    None,
    "references/a.md",
    ["assets/a.md"],
    ["../SKILL.md"],
    ["references/../SKILL.md"],
    ["/etc/passwd"],
    ["references\\a.md"],
    ["references/"],
    ["references/a.md", "references/a.md"],
])
def test_parse_metadata_rejects_invalid_optional_references(bad_value):
    frontmatter = {"name": "demo-skill", "description": "Valid description.", "optional_references": bad_value}
    text = f"---\n{json.dumps(frontmatter)}\n---\n\n# Heading\n"
    with pytest.raises(ValueError, match="optional reference|optional_references"):
        skills.parse_metadata(text)


def test_metadata_and_retrospective_reject_missing_and_symlinked_optional_references(tmp_path):
    missing = _write_skill(tmp_path / "missing-skill", "missing-skill", optional_refs=["references/absent.md"])
    with pytest.raises(ValueError, match="missing declared optional reference"):
        skills.metadata(missing)

    files = {
        "SKILL.md": {
            "text": "---\nname: retro-skill\ndescription: Retro test.\noptional_references:\n  - references/gone.md\n---\n\n# Body\n",
            "executable_bits": 0,
        },
    }
    with pytest.raises(ValueError, match="missing declared optional reference"):
        retrospectives._file_manifest(files, "retro-skill")

    if os.name == "posix":
        outside = tmp_path / "secret.md"
        outside.write_text("# Secret\n", encoding="utf-8")

        sym_file = _write_skill(tmp_path / "sym-file", "sym-file", optional_refs=["references/card.md"])
        (sym_file / "references").mkdir()
        (sym_file / "references" / "card.md").symlink_to(outside)
        with pytest.raises(ValueError, match="missing declared optional reference"):
            skills.metadata(sym_file)

        sym_dir = _write_skill(tmp_path / "sym-dir", "sym-dir", optional_refs=["references/card.md"])
        outside_dir = tmp_path / "outside-refs"
        outside_dir.mkdir()
        (outside_dir / "card.md").write_text("# Escaped\n", encoding="utf-8")
        (sym_dir / "references").symlink_to(outside_dir, target_is_directory=True)
        with pytest.raises(ValueError, match="missing declared optional reference"):
            skills.metadata(sym_dir)

        real_skill = _write_skill(
            tmp_path / "real-skill", "real-skill",
            optional_refs=["references/card.md"], extra_files={"references/card.md": b"# Ok\n"},
        )
        sym_root = tmp_path / "linked-skill"
        sym_root.symlink_to(real_skill, target_is_directory=True)
        with pytest.raises(ValueError, match="ordinary directory"):
            skills.metadata(sym_root)


def _check_optional_listing(view, card_a_uri, card_empty_uri, mandatory_uri):
    # Compact (<65536B) MCP tool metadata also surfaces optional_reference=true guidance for Antigravity scopes.
    if importlib.util.find_spec("mcp") is not None:
        tools = asyncio.run(task_mcp._build_server(view).list_tools())
        descriptions = {tool.name: tool.description or "" for tool in tools}
        assert "optional_reference=true" in descriptions["list"]
        assert "optional_reference=true" in descriptions["read"]

    listed, offset = [], 0
    while offset is not None:
        page = view.list(offset=offset)
        listed.extend(page["files"])
        offset = page["next_offset"]
    by_uri = {item["uri"]: item for item in listed}
    assert by_uri[card_a_uri]["inlined_in_prompt"] is False and by_uri[card_a_uri]["optional_reference"] is True
    assert by_uri[card_empty_uri]["inlined_in_prompt"] is False and by_uri[card_empty_uri]["optional_reference"] is True
    assert by_uri[mandatory_uri]["inlined_in_prompt"] is False and "optional_reference" not in by_uri[mandatory_uri]

    # Only an explicit ingestion contract requests complete coverage of mandatory.md.
    card_page = view.read(card_a_uri, start_line=2, end_line=2)
    assert card_page["content"] == "Line two detail.\n" and "unread_ranges" not in card_page
    mand_page = view.read(mandatory_uri)
    assert mand_page["required_remaining"] == 0 and mand_page["next_required"] is None


def test_project_skill_optional_references_end_to_end_scope_audit_and_text_only(tmp_path):
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    init_git_repo(repo, {"README.md": "demo\n"}, message="init")
    projects.create(state, "demo", repo)
    recipe = workflows.install_preset(state, "training-optimization-loop")
    root = recipe["root"]
    definition = workflows.get(state, root["id"], root["version"])["definition"]
    grant = {"schema_version": 1, "permissions": definition["permissions"], "limits": definition["limits"]}

    # Build a project PKB skill with 2 optional cards (one empty), plus 1 undeclared mandatory attachment.
    card_a = b"# Card A\nLine two detail.\nLine three detail.\nLine four detail.\n"
    card_empty = b""
    mandatory = b"Mandatory checklist line.\n"
    skill_src = _write_skill(
        tmp_path / "custom-pkb",
        "custom-pkb",
        optional_refs=["references/card-a.md", "references/card-empty.md"],
        extra_files={
            "references/card-a.md": card_a,
            "references/card-empty.md": card_empty,
            "references/mandatory.md": mandatory,
        },
    )
    imported = skills.import_bundle(state, "demo", skill_src)
    selector = f"project:custom-pkb@{imported['digest']}"

    stage = tmp_path / "staged"
    manifest = tmp_path / "manifest"
    workflows.stage_leaf_skills(
        stage, {"root/execute": [selector]}, indexed_leaves={"root/execute"},
        project_sources={selector: Path(imported["path"])},
    )
    workflows.prepare_manifest(state.root, root["id"], root["version"], grant, manifest, leaf_skill_root=stage)
    checked = workflows.inspect_manifest(manifest, material=True)
    writer_leaf = next(inst for inst in checked["composition"]["instances"] if inst["path"] == "root/execute")
    assert "Line two detail." not in writer_leaf["prompt"]
    assert "Mandatory checklist line." not in writer_leaf["prompt"]

    # When a leaf is NOT indexed (inline=True), mandatory attachments inline while optional_references stay uninlined and optional.
    inline_stage = tmp_path / "staged-inline"
    inline_manifest = tmp_path / "manifest-inline"
    workflows.stage_leaf_skills(
        inline_stage, {"root/execute": [selector]}, indexed_leaves=set(),
        project_sources={selector: Path(imported["path"])},
    )
    workflows.prepare_manifest(state.root, root["id"], root["version"], grant, inline_manifest, leaf_skill_root=inline_stage)
    inline_checked = workflows.inspect_manifest(inline_manifest, material=True)
    inline_writer = next(inst for inst in inline_checked["composition"]["instances"] if inst["path"] == "root/execute")
    assert "Mandatory checklist line." in inline_writer["prompt"]
    assert "Line two detail." not in inline_writer["prompt"]
    inline_input = tmp_path / "inline.input"
    workflows.prepare_input_from_manifest(inline_manifest, "root/execute", b'{"goal":"Inline check"}', inline_input, 65_536)
    inline_prepared = workflows.inspect_input(inline_input, material=True)
    inline_projected = workflows.projected_resources(workflows.input_assets(inline_prepared), inline_writer, {})
    prefix = f"definitions/shared-skills/custom-pkb/{imported['digest']}"
    card_a_uri = f"{prefix}/references/card-a.md"
    card_empty_uri = f"{prefix}/references/card-empty.md"
    mandatory_uri = f"{prefix}/references/mandatory.md"
    assert mcp_resources.is_inlined_in_prompt(mandatory_uri, inline_projected[mandatory_uri]) is True
    assert mcp_resources.is_inlined_in_prompt(card_a_uri, inline_projected[card_a_uri]) is False
    assert mcp_resources.is_optional_reference(card_a_uri, inline_projected[card_a_uri]) is True

    run_id = "7" * 32
    prepared_path = tmp_path / f"{run_id}.input"
    workflows.prepare_input_from_manifest(
        manifest, "root/execute", b'{"goal":"Test optional references"}', prepared_path, 65_536,
        inventory_root=tmp_path, manifest_digest=checked["digest"],
    )
    prepared = workflows.inspect_input(prepared_path, material=True)
    uninlined = mcp_scope.uninlined_skill_attachments(workflows.input_assets(prepared), writer_leaf)
    assert any("mandatory.md" in item for item in uninlined)
    assert not any("card-a.md" in item or "card-empty.md" in item for item in uninlined)
    with pytest.raises(ValueError, match="Text-only receipt lacks complete attachment delivery"):
        observer_input._resources(state, {"input": prepared}, writer_leaf, 1, "text-only")

    scope_path = tmp_path / f"{run_id}.scope.json"
    frozen = mcp_scope.freeze(prepared, run_id, scope_path, max_response_bytes=9_216,
                              exhaustive_ingestion=[mandatory_uri])
    scope_doc = json.loads(scope_path.read_text(encoding="utf-8"))
    view = mcp_view.ResourceView.load(scope_path, frozen["sha256"])

    _check_optional_listing(view, card_a_uri, card_empty_uri, mandatory_uri)

    mand_sha = scope_doc["files"][mandatory_uri]["sha256"]
    card_a_sha = scope_doc["files"][card_a_uri]["sha256"]
    card_empty_sha = scope_doc["files"][card_empty_uri]["sha256"]

    # 1) Mixed failure case: intact optional read MUST NOT mask a 1-byte gap on mandatory.md.
    slice_offset = card_a.index(b"Line two")
    slice_len = len(b"Line two detail.\n")
    partial_mand = _read_event(run_id, mandatory_uri, mand_sha, len(mandatory), 0, len(mandatory) - 1, "1" * 64)
    card_slice_1 = _read_event(run_id, card_a_uri, card_a_sha, len(card_a), slice_offset, slice_len, "2" * 64)
    with pytest.raises(mcp_audit.IncompleteResourceCoverageError, match="mandatory.md") as exc_info:
        mcp_audit.verify_reads(
            scope_doc, _audit_bytes(scope_doc, [partial_mand, card_slice_1]),
            delivered_output_digests=frozenset({"1" * 64, "2" * 64}),
        )
    assert exc_info.value.missing == [{
        "uri": mandatory_uri, "size": len(mandatory), "covered_bytes": len(mandatory) - 1, "missing_bytes": 1,
    }]

    # 2) Full mandatory read + 0 optional reads passes cleanly with no optional_references_read entry.
    full_mand = _read_event(run_id, mandatory_uri, mand_sha, len(mandatory), 0, len(mandatory), "1" * 64)
    verified_zero_opt = mcp_audit.verify_reads(
        scope_doc, _audit_bytes(scope_doc, [full_mand]), delivered_output_digests=frozenset({"1" * 64}),
    )
    assert set(verified_zero_opt["attachments"]) == {mandatory_uri}
    assert "optional_references_read" not in verified_zero_opt

    # 3) Overlapping, repeated, and disjoint optional reads compute exact merged union bytes; empty files expose no bytes.
    overlap_start = slice_offset + 5
    overlap_len = 15  # extends 3 bytes past slice_offset + slice_len
    disjoint_start = card_a.index(b"Line four")
    disjoint_len = len(b"Line four detail.\n")
    card_overlap = _read_event(run_id, card_a_uri, card_a_sha, len(card_a), overlap_start, overlap_len, "3" * 64)
    card_repeat = _read_event(run_id, card_a_uri, card_a_sha, len(card_a), slice_offset, slice_len, "2" * 64)
    card_disjoint = _read_event(run_id, card_a_uri, card_a_sha, len(card_a), disjoint_start, disjoint_len, "4" * 64)
    empty_read = _read_event(run_id, card_empty_uri, card_empty_sha, 0, 0, 0, "5" * 64)
    expected_union = (overlap_start + overlap_len - slice_offset) + disjoint_len
    verified_merged = mcp_audit.verify_reads(
        scope_doc,
        _audit_bytes(scope_doc, [full_mand, card_slice_1, card_overlap, card_repeat, card_disjoint, empty_read]),
        delivered_output_digests=frozenset({"1" * 64, "2" * 64, "3" * 64, "4" * 64, "5" * 64}),
    )
    assert verified_merged["optional_references_read"] == {
        card_a_uri: {"sha256": card_a_sha, "size": len(card_a), "read_bytes": expected_union},
    }

    # 4) Tampered/missing native delivery digest on an optional reference read fails closed.
    with pytest.raises(ValueError, match="Optional reference read lacks intact native delivery"):
        mcp_audit.verify_reads(
            scope_doc, _audit_bytes(scope_doc, [full_mand, card_slice_1]),
            delivered_output_digests=frozenset({"1" * 64}),
        )


@requires_task_mcp
def test_optional_only_workspace_writer_retains_mcp_receipt_and_text_only_permits_optional_only(tmp_path):
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    init_git_repo(repo, {"README.md": "demo\n"}, message="init")
    projects.create(state, "demo", repo)

    # Optional-only project Skill attached to a workspace-task-mcp writer (dev-loop root/develop, no repo_view/evidence).
    opt_only = _write_skill(
        tmp_path / "writer-cards", "writer-cards",
        optional_refs=["references/card.md"], extra_files={"references/card.md": b"# Card\nHint.\n"},
    )
    imported = skills.import_bundle(state, "demo", opt_only)
    selector = f"project:writer-cards@{imported['digest']}"
    admitted = engine.start_run(
        state,
        raw_config={
            "project": "demo",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Verify optional-only workspace writer keeps MCP receipt verification",
            "leaf_skills": {"root/develop": [selector]},
            "checkpoints": {"develop": {"mode": "human", "when": "after"}},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    assert "root/develop" not in admitted["admission"]["mandatory_skill_attachments"]
    assert "root/develop" in admitted["admission"]["optional_skill_references"]
    dev_leaf = next(leaf for leaf in admitted["leaves"] if leaf["path"] == "root/develop")
    assert _agent_receipts.requires_mcp_receipt(admitted, dev_leaf) is True
    assert _agent_receipts.requires_mcp_receipt(admitted, dev_leaf, native=False) is False

    # End-to-end: custom runner executes optional-only writer without MCP grant; mandatory attachment still blocks it.
    called_paths: list[str] = []

    def custom_runner(req):
        called_paths.append(req["leaf"]["path"])
        return {"status": "succeeded", "summary": "ok", "verdict": "approve"}

    paused = engine.advance_run(state, admitted["run_id"], leaf_runner=custom_runner)
    assert called_paths == ["root/develop"] and paused["status"] == "awaiting_decision"
    events = engine.read_run_events(state, admitted["run_id"], after_seq=0, limit=200)["events"]
    dev_dispatches = [e["details"] for e in events if e["event"] == "leaf_dispatched" and e["details"].get("node") == "root/develop"]
    assert dev_dispatches and dev_dispatches[0].get("grant_sha256") is None

    mandatory_skill = _write_skill(
        tmp_path / "writer-mandatory", "writer-mandatory",
        extra_files={"references/req.md": b"# Mandatory\nMust read.\n"},
    )
    mand_imported = skills.import_bundle(state, "demo", mandatory_skill)
    mand_run = engine.start_run(
        state,
        raw_config={
            "project": "demo",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Verify mandatory leaf skill still blocks custom runner",
            "leaf_skills": {"root/develop": [f"project:writer-mandatory@{mand_imported['digest']}"]},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    assert "root/develop" in mand_run["admission"]["mandatory_skill_attachments"]
    with pytest.raises(ValueError, match="frozen Task MCP resources require the native runner"):
        engine.advance_run(state, mand_run["run_id"], leaf_runner=custom_runner)

    # Text-only mode still permits an optional-only leaf without mandatory attachments.
    recipe = workflows.install_preset(state, "training-optimization-loop")
    root = recipe["root"]
    definition = workflows.get(state, root["id"], root["version"])["definition"]
    grant = {"schema_version": 1, "permissions": definition["permissions"], "limits": definition["limits"]}
    manifest = tmp_path / "manifest"
    workflows.prepare_manifest(state.root, root["id"], root["version"], grant, manifest)
    checked = workflows.inspect_manifest(manifest, material=True)
    writer_leaf = next(inst for inst in checked["composition"]["instances"] if inst["path"] == "root/execute")
    prepared_path = tmp_path / "plan.input"
    workflows.prepare_input_from_manifest(
        manifest, "root/execute", b'{"goal":"Text-only check"}', prepared_path, 65_536,
        inventory_root=tmp_path, manifest_digest=checked["digest"],
    )
    prepared = workflows.inspect_input(prepared_path, material=True)
    assert mcp_scope.uninlined_skill_attachments(workflows.input_assets(prepared), writer_leaf) == []
    observer_input._resources(state, {"input": prepared}, writer_leaf, 1, "text-only")


def test_operator_evidence_and_non_reference_cannot_spoof_optional_reference():
    ev_uri = f"operator-evidence/0001/{'a' * 64}.txt"
    ev_details = {
        "sha256": "a" * 64, "size": 10,
        "sources": [{"kind": "operator_evidence", "ordinal": 1, "name": "log.txt", "sha256": "a" * 64, "size": 10, "optional_reference": True}],
    }
    assert mcp_resources.is_optional_reference(ev_uri, ev_details) is False

    # Schema rejects optional_reference on operatorEvidenceSource.
    op_schema = {**mcp_cleanup.SCOPE_SCHEMA["$defs"]["operatorEvidenceSource"], "$defs": mcp_cleanup.SCOPE_SCHEMA["$defs"]}
    with pytest.raises(ValueError, match="Additional properties are not allowed"):
        contracts.validate(ev_details["sources"][0], op_schema, "operatorEvidenceSource")

    def_source = {
        "instance": "root/leaf",
        "definition": {"kind": "agent", "id": "demo", "version": "1.0.0", "digest": "b" * 64},
        "resource_id": "demo-skill",
        "path": "skills/demo",
        "uri": "definitions/agent/demo/1.0.0/skills/demo",
        "optional_reference": True,
    }
    shared_source = {
        **def_source,
        "path": "leaf-skills/demo",
        "uri": f"definitions/shared-skills/demo/{'c' * 64}",
    }
    indexed = {**shared_source, "indexed_skill": True}
    for uri in (indexed["uri"], indexed["uri"] + "/", indexed["uri"] + "-other/SKILL.md"):
        assert not mcp_resources.is_optional_reference(uri, {"sources": [indexed]})
    assert not mcp_resources.is_optional_reference(def_source["uri"] + "/references/card.md",
                                                    {"sources": [{**def_source, "indexed_skill": True}]})
    schema = {**mcp_cleanup.SCOPE_SCHEMA["$defs"]["definitionSource"], "$defs": mcp_cleanup.SCOPE_SCHEMA["$defs"]}
    with pytest.raises(ValueError, match="optional_reference.*dependency"):
        contracts.validate({k: v for k, v in indexed.items() if k != "optional_reference"}, schema, "definitionSource")
    # Nested assets/references/, non-references/, trailing slash, and unrelated roots are all rejected.
    for spoofed_uri, source in (
        ("definitions/agent/demo/1.0.0/skills/demo/assets/template.md", def_source),
        ("definitions/agent/demo/1.0.0/skills/demo/assets/references/template.md", def_source),
        (f"definitions/shared-skills/demo/{'c' * 64}/assets/references/template.md", shared_source),
        ("definitions/agent/other/1.0.0/skills/other/references/card.md", def_source),
        ("definitions/agent/demo/1.0.0/skills/demo/references/", def_source),
    ):
        assert mcp_resources.is_optional_reference(spoofed_uri, {"sources": [source]}) is False, spoofed_uri

    # Valid direct children under <skill_uri>/references/ pass; mixed mandatory+optional sources stay mandatory.
    emb_ref = "definitions/agent/demo/1.0.0/skills/demo/references/card.md"
    shared_ref = f"definitions/shared-skills/demo/{'c' * 64}/references/sub/card.md"
    assert mcp_resources.is_optional_reference(emb_ref, {"sources": [def_source]}) is True
    assert mcp_resources.is_optional_reference(shared_ref, {"sources": [shared_source]}) is True
    mandatory_source = deepcopy(def_source)
    del mandatory_source["optional_reference"]
    assert mcp_resources.is_optional_reference(emb_ref, {"sources": [def_source, mandatory_source]}) is False
    assert mcp_resources.is_required_attachment(emb_ref, {"sources": [def_source, mandatory_source]}) is True
    assert mcp_resources.is_required_attachment(emb_ref, {"sources": [def_source]}) is False


def _report_run(state, **overrides):
    config = {"project": "demo", "workflow": "evidence-report", "goal": "Analyze", "mode": "task-mcp",
              "routing": {"node_overrides": {"root/author": {
                  "backend": "codex", "model": "gpt-6.3-astra", "effort": "xhigh"}}}}
    return engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False, **overrides))


@requires_task_mcp
def test_default_project_skill_catalog_is_frozen_optional_and_exposure_requires_a_read(tmp_path):
    from ergora.autopilot.coordination import _incident_projection
    from ergora.autopilot.inputs import _admission
    from ergora.autopilot.state import _store

    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    init_git_repo(repo, {"README.md": "demo\n"}, message="init")
    projects.create(state, "demo", repo)
    source = _write_skill(tmp_path / "local-guide", "local-guide",
                          extra_files={"references/hint.md": b"Hint", "assets/example.txt": b"Example"})
    (source / "SKILL.md").write_text("---\nname: local-guide\ndescription: |\n  Alpha\n  Beta\n---\n" + "private body" * 20000)
    doc = skills.import_bundle(state, "demo", source)
    path, prefix = "root/author", f"definitions/shared-skills/local-guide/{doc['digest']}"
    run = _report_run(state)
    index = run["admission"]["project_skill_index"]
    assert index == {path: [{"name": "local-guide", "digest": doc["digest"], "uri_prefix": prefix}]}
    assert not run["admission"]["leaf_skills"] and path in run["admission"]["optional_skill_references"]
    assert path not in run["admission"]["mandatory_skill_attachments"]
    directory = _store.run_dir(state, run["run_id"])
    manifest = directory / "manifest"
    checked = workflows.inspect_manifest(manifest, material=True)
    skills.deactivate(state, "demo", "local-guide")
    assert not _report_run(state)["admission"].get("project_skill_index")
    _admission.verify_leaf_skill_bindings(checked, run)
    forged = deepcopy(run)
    forged["admission"]["project_skill_index"][path][0]["uri_prefix"] += "-forged"
    with pytest.raises(ValueError, match="project_skill_index"):
        _admission.verify_leaf_skill_bindings(checked, forged)
    attempt = "8" * 32
    destination = directory / (attempt + ".input")
    workflows.prepare_input_from_manifest(manifest, path, b"Inspect", destination, 65536,
                                          inventory_root=directory, manifest_digest=checked["digest"])
    prompt = (destination / "prompt.txt").read_text()
    assert f"- local-guide: Alpha Beta [Task MCP: {prefix}/SKILL.md]" in prompt
    assert "private body" not in prompt and prompt.count(prefix) == 1
    scope_path = directory / (attempt + ".scope.json")
    prepared = workflows.inspect_input(destination, material=True)
    mcp_scope.freeze(prepared, attempt, scope_path, max_response_bytes=9216)
    scope = json.loads(scope_path.read_bytes())
    for rel in ("SKILL.md", "references/hint.md", "assets/example.txt"):
        uri = f"{prefix}/{rel}"
        details = scope["files"][uri]
        assert details["sources"][0]["indexed_skill"] and details["sources"][0]["optional_reference"]
        assert not mcp_resources.is_inlined_in_prompt(uri, details) and mcp_resources.is_optional_reference(uri, details)
    artifact = prefix + "/SKILL.md"
    data = scope["files"][artifact]
    event = _read_event(attempt, artifact, data["sha256"], data["size"], 0, 50, "a" * 64)
    reads = mcp_audit.verify_reads(scope, _audit_bytes(scope, [event]), delivered_output_digests=frozenset({"a" * 64}))
    assert set(reads["optional_references_read"]) == {artifact}
    projection = observer_input.read_incident_projection(state, run["run_id"])
    embedded = projection["skill_digests"][path]["ergora-evidence-report"]
    assert projection["skill_sources"][path]["ergora-evidence-report"] == "embedded"
    original = {path: {"ergora-evidence-report": embedded}}
    expected = {path: {"local-guide": doc["digest"]}}
    assert projection["skill_digests"] == original and projection["indexed_skills_unread"] == expected
    eof = _read_event(attempt, artifact, data["sha256"], data["size"], data["size"], 0, "b" * 64)
    empty = mcp_audit.verify_reads(scope, _audit_bytes(scope, [eof]), delivered_output_digests=frozenset({"b" * 64}))
    assert "optional_references_read" not in empty
    _incident_projection.project_indexed_skills(projection, state, run, {}, {attempt: {"node": path, **empty}})
    assert projection["skill_digests"] == original and projection["indexed_skills_unread"] == expected
    _incident_projection.project_indexed_skills(projection, state, run, {}, {attempt: {"node": "root/other", **reads}})
    assert projection["skill_digests"] == original
    _incident_projection.project_indexed_skills(projection, state, run, {}, {attempt: {"node": path, **reads}})
    assert projection["skill_digests"] == {path: {**original[path], **expected[path]}}
    assert projection["indexed_skills_unread"] == {}


@pytest.mark.parametrize("description", ["Short", "字" * 255])
@requires_task_mcp
def test_project_skill_index_orders_scoped_heads_and_caps_by_count_and_utf8(tmp_path, description):
    from ergora.autopilot.state import _store

    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    init_git_repo(repo, {"README.md": "demo\n"}, message="init")
    projects.create(state, "demo", repo)
    for name in [*(f"guide-{i:02}" for i in range(13)), "role", "specific"]:
        source = tmp_path / name
        source.mkdir()
        scope = {"specific": "leaves: [author]", "role": "roles: [inspector]"}.get(name, "")
        (source / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\napplies_to: {{{scope}}}\n---\nBody")
        skills.import_bundle(state, "demo", source)
    baseline = _report_run(state, project_skills=False)
    run = _report_run(state)
    names = [item["name"] for item in run["admission"]["project_skill_index"]["root/author"]]
    assert names[:2] == ["specific", "role"] and names[2:] == sorted(names[2:])
    assert len(names) == 12 if description == "Short" else 2 < len(names) < 12
    capped, = [d for d in run["admission"]["diagnostics"] if d["code"] == "project_skill_index_capped"]
    assert len(capped["names"]) == 15 - len(names)

    def size(record):
        checked = workflows.inspect_manifest(_store.run_dir(state, record["run_id"]) / "manifest", material=True)
        return checked["composition"]["usage"]["material_bytes"]

    assert 0 < size(run) - size(baseline) <= 4096


def _interrupt_provider(argv, failure):
    program = argv[2].rsplit("print(json.dumps(", 1)[0]
    if failure == "before-init":
        program = program[:program.index("print(json.dumps(init_ev")] + program[program.index("p = subprocess.Popen"):]
    elif failure == "before-done":
        program = program[:program.index("print(json.dumps({'event': 'step_update'", program.index("out :="))] + (
            "None) for i, u in enumerate(req_uris)]; p.stdin.close(); p.wait(); "
        )
    elif failure == "wrong-output":
        program = program.replace("'output': out", "'output': '{}'")
    elif failure == "foreign-step":
        program = program.replace("'conversation_id': cid, 'step_type': 'tool'",
                                  "'conversation_id': 'another-turn', 'step_type': 'tool'")
    elif failure == "partial":
        program += """import os, signal; print('{"event":', end='', flush=True); os.kill(os.getpid(), signal.SIGKILL); """
    argv[2] = program + "sys.exit(1)"


def _sealed_stdout(state, original):
    stdout = state.root / "runs" / original / "stdout.txt"
    raw = stdout.read_bytes()
    digest = agent_sources.record(state, "demo", original)["telemetry"]["source_sha256"]
    assert digest == hashlib.sha256(raw).hexdigest()
    return stdout, raw


def _reject_edited_transcript(state, run, original):
    stdout, raw = _sealed_stdout(state, original)
    events = engine.read_run_events(state, run["run_id"])["events"]
    dispatch, = [e["details"] for e in events if e["event"] == "leaf_dispatched" and e["details"]["agent_run_id"] == original]
    stdout.write_bytes(b" " + raw)
    try:
        with pytest.raises(ValueError, match="native read transcript"):
            if agent_sources.record(state, "demo", original)["status"] == "failed":
                run_delivery.verified_failed_reads(state, "demo", run["run_id"], dispatch)
            else:
                run_delivery.verify_task_mcp_receipt(
                    state, "demo", original, instance=dispatch["node"], input_digest=dispatch["input_digest"],
                    parent_run_id=run["run_id"], dispatch_round=dispatch["round"], grant_sha256=dispatch.get("grant_sha256"),
                )
        if run["status"] == "completed":
            with pytest.raises(ValueError, match="transcript|telemetry|original attempt"):
                observer_input.read_incident_projection(state, run["run_id"])
        else:
            rejected = observer_input.read_incident_projection(state, run["run_id"])
            assert rejected["completeness"] == "incomplete"
            assert "seen" not in rejected["skill_digests"].get("root/author", {})
    finally:
        stdout.write_bytes(raw)


@requires_task_mcp
@pytest.mark.usefixtures("source_task_mcp")
@pytest.mark.parametrize("failure", [None, "incomplete", "exit", "before-init", "before-done", "partial", "manual",
                                     "wrong-output", "foreign-step"])
def test_native_index_reads_survive_failure_and_retry(tmp_path, monkeypatch, failure):
    from fixtures.autopilot_support import install_reader, workspace_reply

    from ergora.agents.backend_adapters.antigravity import AntigravityBackend

    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    init_git_repo(repo, {"README.md": "demo\n"}, message="init")
    projects.create(state, "demo", repo)
    workflow = install_reader(state, tmp_path, "author")
    path = "root/author"
    versions = {name: skills.import_bundle(state, "demo", _write_skill(tmp_path / name, name))["digest"]
                for name in ("seen", "unseen")}
    config = {"project": "demo", "workflow": workflow, "goal": "Analyze", "mode": "task-mcp",
              "auto_accept": failure != "manual", "routing": {"node_overrides": {path: {
                  "backend": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"}}}}
    mandatory = []
    if failure == "incomplete":
        tree = _write_skill(tmp_path / "required", "required", extra_files={"references/check.txt": b"Check"})
        digest = skills.import_bundle(state, "demo", tree)["digest"]
        config["leaf_skills"] = {path: [skills.project_selector("required", digest)]}
        mandatory = [{"path": f"definitions/shared-skills/required/{digest}/references/check.txt"}]
    calls = []

    def command(self, request):
        argv, stdin = workspace_reply(request, {"summary": "Done", "artifacts": {"response": "Analyzed"}})
        reads = mandatory if calls else [{"path": f"definitions/shared-skills/seen/{versions['seen']}/SKILL.md"}]
        if failure == "before-init":
            reads = []
        argv[4] = json.dumps(reads)
        if failure and failure != "incomplete" and not calls:
            _interrupt_provider(argv, failure)
        calls.append(reads)
        return argv, stdin

    monkeypatch.setattr(AntigravityBackend, "command", command)
    run = engine.start_run(state, raw_config=config)
    retry = failure not in (None, "incomplete")
    assert run["status"] == ("failed" if retry else "completed"), run["node_states"]

    def check():
        projection = observer_input.read_incident_projection(State(state.root, read_only=True), run["run_id"])
        assert projection["workflow_digest"], projection
        if failure in ("before-init", "before-done", "wrong-output"):
            assert "seen" not in projection["skill_digests"].get(path, {})
            assert projection["indexed_skills_unread"] == {path: versions}
        else:
            assert projection["skill_digests"].get(path, {}).get("seen") == versions["seen"], str(projection)
            assert "unseen" not in projection["skill_digests"][path]
            assert projection["indexed_skills_unread"] == {path: {"unseen": versions["unseen"]}}
        return projection

    original = run["node_states"][path]["last_run_id"]
    if failure in ("wrong-output", "foreign-step"):
        stdout, raw = _sealed_stdout(state, original)
        event = json.loads(raw.splitlines()[-1])
        step = event["step_update"]
        assert step["state"] == "DONE" and step["tool_name"] == "mcp_ergora_task_read"
        read = AntigravityBackend.native_read_output_digests
        if failure == "foreign-step":
            assert step["conversation_id"] != event["conversation_id"]
            with pytest.raises(ValueError, match="step_update belongs to an unknown conversation"):
                read(stdout.parent, interrupted=True)
            rejected = observer_input.read_incident_projection(state, run["run_id"])
            assert rejected["completeness"] == "incomplete" and not rejected["workflow_digest"]
            assert "seen" not in rejected["skill_digests"].get(path, {})
            return
        assert read(stdout.parent, interrupted=True) == {canonical_sha256({})}
    check()
    if failure == "before-init":
        assert _sealed_stdout(state, original)[1] == b""
    if failure in (None, "exit", "before-init"):
        _reject_edited_transcript(state, run, original)
    if retry:
        audit = (state.root / "runs" / f"{original}.mcp-native.jsonl").read_bytes()
        assert b"tools/list" in audit
        assert (b"tools/call" in audit) == (failure != "before-init")
        run = engine.retry_failed_run(state, run["run_id"])
        assert run["status"] == ("awaiting_acceptance" if failure == "manual" else "completed"), run["node_states"]
        assert len(calls) == 2 and calls[1] == mandatory
        assert check()["completeness"] == "verified"
        if failure == "manual":
            return
        if failure in ("exit", "before-init"):
            _reject_edited_transcript(state, run, original)
    scope = state.root / "runs" / f"{original}.scope.json"
    raw = scope.read_bytes()
    scope.write_bytes(raw + b" ")
    with pytest.raises(ValueError, match="scope|Scope"):
        observer_input.read_incident_projection(state, run["run_id"])
    scope.write_bytes(raw)
    audit = state.root / "runs" / f"{original}.mcp-native.jsonl"
    audit.write_bytes(audit.read_bytes().replace(b"{", b"{ ", 1))
    with pytest.raises(ValueError, match="audit|receipt"):
        observer_input.read_incident_projection(state, run["run_id"])


@requires_task_mcp
@pytest.mark.usefixtures("source_task_mcp")
def test_evaluation_credits_only_the_approving_attempts_skill_reads(tmp_path, monkeypatch):
    from fixtures.autopilot_support import install_reader, workspace_reply

    from ergora.agents.backend_adapters.antigravity import AntigravityBackend

    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    init_git_repo(repo)
    projects.create(state, "demo", repo)
    workflow = install_reader(state, tmp_path, "review")
    digests = {}
    for name in ("first", "second"):
        source = tmp_path / name
        source.mkdir()
        (source / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Check\napplies_to: {{roles: [reviewer]}}\n---\nInspect")
        digests[name] = skills.import_bundle(state, "demo", source)["digest"]
    path = "root/review"
    config = {"project": "demo", "workflow": workflow, "goal": "Check", "mode": "task-mcp", "auto_accept": True,
              "routing": {"backend": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh",
                          "allow_provider_switch": True, "backend_reason": "Local process fixture"}}
    reads = iter(digests)

    def command(self, request):
        name = next(reads)
        argv, stdin = workspace_reply(request, {"summary": "Done", "decision": "approve", "artifacts": {"response": "Checked"}})
        argv[4] = json.dumps([{"path": f"definitions/shared-skills/{name}/{digests[name]}/SKILL.md"}])
        if name == "first":
            _interrupt_provider(argv, "exit")
        return argv, stdin

    monkeypatch.setattr(AntigravityBackend, "command", command)
    preview = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    slot = {"kind": "fault", "slot_id": "probe", "workload_sha256": eval_ledger.workload_sha256(preview)}
    plans = {name: {"subject_kind": "skill", "subject_digest": digest, "leaf": path} for name, digest in digests.items()}
    cohorts = {name: experience.schedule_evaluation(state, project="demo", plan={**plan, "slots": [slot]})["cohort_digest"]
               for name, plan in plans.items()}
    run = engine.start_run(state, raw_config=config)
    assert run["status"] == "failed"
    rid = run["run_id"]
    retried = engine.retry_failed_run(state, rid)
    assert retried["status"] == "completed", retried["node_states"]
    projection = observer_input.read_incident_projection(state, rid)
    assert digests.items() <= projection["skill_digests"][path].items()
    production = {"window": {"start": preview["created_at"], "end": now()}, "sampling_policy": {"sample_size": 1}, "seed": "s"}
    reader = State(state.root, read_only=True)
    for name, plan in plans.items():
        for subject in (plan, {k: v for k, v in plan.items() if k != "leaf"}):
            members, _ = experience.approval_sampling_frame(reader, project="demo", plan={**subject, "production": production})
            assert [m["projection_sha256"] for m in members] == ([canonical_sha256(projection)] if name == "second" else [])
    options = {"project": "demo", "slot_id": "probe", "observation": {"status": "completed", "run_id": rid, "violations": []}}
    with pytest.raises(ValueError, match="exposure"):
        experience.observe_evaluation(state, **options, cohort_digest=cohorts["first"])
    observed = experience.observe_evaluation(state, **options, cohort_digest=cohorts["second"])
    assert observed["decision"] == "approve"
    assert experience.evaluation_summary(state, project="demo", cohort_digest=cohorts["second"])["d4"]["k"] == 1


@requires_task_mcp
@pytest.mark.usefixtures("source_task_mcp", "supported_headless_preflight")
@pytest.mark.parametrize("action", ["complete", "stop", "abandon"])
def test_workspace_index_reads_survive_external_wait_and_resume(tmp_path, monkeypatch, action):
    from fixtures.autopilot_support import (
        measure_request,
        measurement_check,
        measurement_contract,
        trial_review,
        workspace_reply,
    )

    from ergora.agents.backend_adapters.antigravity import AntigravityBackend
    from ergora.autopilot.state import external_ops

    state, repo = State(tmp_path / "state"), tmp_path / "repo"
    init_git_repo(repo, {"model.py": "VALUE = 0\n"}, message="Baseline")
    projects.create(state, "demo", repo)
    versions = {name: skills.import_bundle(state, "demo", _write_skill(tmp_path / name, name))["digest"]
                for name in ("seen", "unseen")}
    config = {"project": "demo", "workflow": "training-optimization-loop", "workspace_dir": str(repo),
              "goal": "Reduce latency", "budget": {"max_rounds": 1},
              "routing": {"backend": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh",
                          "allow_provider_switch": True, "backend_reason": "Local CLI fixture"}}
    writers = []

    def command(self, request):
        reply = {"summary": "Plan", "artifacts": {"response": "Test candidate"}}
        if request.role == "implementer":
            assert request.mode == "workspace-task-mcp"
            writers.append(request)
            if len(writers) == 1:
                (repo / "model.py").write_text("VALUE = 1\n")
                subprocess.run(["git", "commit", "-qam", "Trial"], cwd=repo, check=True)
                wait = {"provider": "slurm", "external_handle": "job-42", "summary": "Queued"}
                reply = {"summary": "Wait", "artifacts": {"response": json.dumps({"external_wait": wait})}}
            else:
                assert check()["completeness"] == "incomplete"
                candidate = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
                reply = {"summary": "Measured", **measure_request(candidate)}
        elif request.role != "experiment-planner":
            reply = {"summary": "Approved", "decision": "approve", **trial_review(prompt=request.prompt, delta="+12%")}
        argv, stdin = workspace_reply(request, reply, usage={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120})
        if request.role == "implementer" and len(writers) == 1:
            argv[4] = json.dumps([{"path": f"definitions/shared-skills/seen/{versions['seen']}/SKILL.md"}])
        return argv, stdin

    monkeypatch.setattr(AntigravityBackend, "command", command)
    config.update(acceptance_command=measurement_check(monkeypatch), measurement_contract=measurement_contract())
    paused = engine.start_run(state, raw_config=config)
    assert paused["status"] == "waiting_external", paused["node_states"]
    run_id = paused["run_id"]

    def check():
        projection = observer_input.read_incident_projection(state, run_id)
        path = "root/execute"
        assert projection["skill_digests"].get(path, {}).get("seen") == versions["seen"], str(projection)
        assert projection["indexed_skills_unread"][path] == {"unseen": versions["unseen"]}
        return projection

    assert check()["status"] == "waiting_external"
    original = paused["in_flight"]["agent_run_id"]
    op = external_ops.operation_for_attempt(state, run_id, original)
    assert op is not None
    if action == "stop":
        resumed = engine.stop_run(state, run_id)
    else:
        external_ops.resolve_external_operation(state, op["op_id"], action=action, note="Operator resolution")
        resumed = engine.advance_run(state, run_id)
    if action != "complete":
        assert resumed["status"] == "stopped" and len(writers) == 1
        projection = check()
        assert projection["completeness"] == "incomplete"
        assert any(c["attempt"] == original and c["status"] == "missing_receipt" for c in projection["captures"])
        return
    assert len(writers) == 2 and resumed["status"] == "awaiting_acceptance", resumed["node_states"]
    completed = engine.decide_run(state, run_id, action="approve")
    assert completed["status"] == "completed"
    assert check()["completeness"] == "verified"
    _reject_edited_transcript(state, completed, original)


def test_interrupted_native_transcript_requires_intact_complete_lines(tmp_path):
    from ergora.agents.backend_adapters.antigravity import AntigravityBackend

    stdout = tmp_path / "stdout.txt"
    stdout.write_bytes(b'{"event":')
    read = AntigravityBackend.native_read_output_digests
    assert read(tmp_path, interrupted=True) == frozenset()
    opening = b'{"event":"init","conversation_id":"original"}\n'
    stdout.write_bytes(opening + b'{"event":')
    with pytest.raises(ValueError, match="native read transcript"):
        read(tmp_path)
    stdout.write_bytes(opening + b'broken\n{"event":')
    with pytest.raises(ValueError, match="native read transcript"):
        read(tmp_path, interrupted=True)
    stdout.write_bytes(opening + b'{"event":"step_update","conversation_id":"foreign"}\n{"event":')
    with pytest.raises(ValueError, match="unknown conversation"):
        read(tmp_path, interrupted=True)
