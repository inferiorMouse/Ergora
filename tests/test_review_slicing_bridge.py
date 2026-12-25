"""Large review plans, scoped source packets and independent audit material."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
from fixtures.review_support import make_packet_source, make_restricted_composition_prepared, packet_commit, packet_git

from ergora.agents import review_requests, runs
from ergora.autopilot.inputs import _snapshots
from ergora.autopilot.state import _projections
from ergora.configuration import projects
from ergora.definitions import workflows
from ergora.interfaces import cli
from ergora.review import map_bundle, packets, partitions, preflight, tiering
from ergora.runtime.process import processes
from ergora.storage.state import State


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


@pytest.fixture
def review(capsys):
    def invoke(*args, error=False):
        status = cli.main(["review", *map(str, args)])
        output = capsys.readouterr()
        assert status == (2 if error else 0), output.err
        return output.err if error else json.loads(output.out)
    return invoke


@pytest.fixture
def comparison(tmp_path, review):
    repo = tmp_path / "project"
    repo.mkdir()
    packet_git(repo, "init", "-q")
    packet_git(repo, "config", "core.autocrlf", "false")
    (repo / "api.py").write_bytes(b"def get(key): return key\n")
    packet_git(repo, "add", ".")
    base = packet_commit(repo, "original")
    (repo / "api.py").write_bytes(b"def get(key, timeout): return key\n")
    packet_git(repo, "add", ".")
    packet_commit(repo, "change signature")
    (repo / "client.py").write_bytes(b"from api import get\nvalue = get(1)\n")
    packet_git(repo, "add", ".")
    head = packet_commit(repo, "add consumer")
    request = tmp_path / "requirements.md"
    request.write_bytes(b"Check all affected callers.")
    directory = tmp_path / "plan"
    receipt = review("plan", repo, "--directory", directory, "--repository-id", "project", "--base", base,
                     "--head", "HEAD", "--max-files", 1, "--emit-slices")
    assert receipt["head"] == head and receipt["slices"] == 2
    assert receipt["plan_sha256"] == _sha((directory / "plan.json").read_bytes())
    _assert_hint(receipt["hint"])
    return repo, directory, request


def _assert_hint(text):
    for term in ("review prepare --from-plan <plan_dir> --slice <id>", "review bundle-slices", "ergora-subsystem-audit"):
        assert term in text


def _prepare(review, comparison, label, *extra, error=False):
    repo, directory, request = comparison
    return review("prepare", repo, "--from-plan", directory, "--slice", label, "--requirements", request,
                  "--directory", directory.parent / label, *extra, error=error)


def test_exact_patch_and_cross_slice_context_survive_packet_projection(comparison, review, tmp_path):
    repo, directory, _ = comparison
    plan = json.loads((directory / "plan.json").read_bytes())
    (repo / "api.py").write_bytes(b"dirty worktree\n")
    shared = []
    for label, primary in (("s0001", "api.py"), ("s0002", "client.py")):
        out = tmp_path / label
        receipt = _prepare(review, comparison, label, "--head", plan["head"][:9])
        assert receipt["slice_binding"]["packet_sha256"] == _sha((out / "packet.json").read_bytes())
        assert review("inspect", out)["slice_binding"] == receipt["slice_binding"]
        packet = packets.read(out, sha256=receipt["packet_sha256"])["packet"]
        assert packet["source"]["diff"].encode() == (directory / "slices" / f"{label}.patch").read_bytes()
        assert packet["source"]["scope"] == [primary] == [row["path"] for row in packet["changes"]]
        assert packet["coverage"]["changed_sources"] == "selected-slice"
        meta = packet["slice"]
        assert meta["id"] == label
        assert meta["slices"] == {"s0001": ["api.py"], "s0002": ["client.py"]}
        shared.append(meta["interface_index"])
        record = json.loads((directory / "slices" / f"{label}.json").read_bytes())
        assert meta["preflight"] == record["preflight"] == receipt["preflight"] == plan["preflight"]
        assert meta["preflight"]["aggregate"] == preflight.aggregate(plan)
        assert meta["preflight"]["aggregate"]["changed_files"] == 2
        assert meta["preflight"]["aggregate"]["security_surfaces"] == {"external input": 1}
        entries, snapshot = _snapshots._snapshot_review_packet(out)
        attachment, = [row for row in entries if row["name"].endswith("-slice.json")]
        assert json.loads(attachment["text"]) == meta
        assert attachment["source_paths"] == ["api.py", "client.py"]
        assert snapshot["changed_paths"] == [primary]
        assert "only slice " + label in entries[0]["text"]
    assert shared[0] == shared[1]
    edge, = shared[0]["edges"]["items"]
    assert (edge["source_slice"], edge["target_slice"]) == ("s0002", "s0001")
    assert {(row["change"], row["signature"]) for row in shared[0]["api_changes"]["items"]} >= {
        ("added", "get(key, timeout)"), ("removed", "get(key)")}
    packet["slice"]["preflight"]["aggregate"]["changed_files"] = 1
    (out / "packet.json").write_bytes(packets.encode(packet))
    with pytest.raises(ValueError, match="slice identity"):
        packets.read(out)


def test_default_plan_replays_rename_and_keeps_changed_instructions_as_context(tmp_path, review):
    repo, anchor, opts = make_packet_source(tmp_path)
    (repo / "src/AGENTS.md").write_bytes(b"Changed instructions\n")
    packet_git(repo, "add", ".")
    head = packet_commit(repo, "instructions")
    plan = tmp_path / "plan"
    review("plan", repo, "--directory", plan, "--repository-id", "demo", "--base", opts["base"],
           "--head", head, "--max-files", 1)
    assert not (plan / "slices").exists()
    data = json.loads((plan / "plan.json").read_bytes())
    renamed, = [c for c in data["changes"] if c["status"] == "R"]
    group, = [s for s in data["slices"] if renamed["change_id"] in s["primary_change_ids"]]
    result = _prepare(review, (repo, plan, opts["requirements"]), group["id"], "--context", "src/train.py")
    doc = packets.read(Path(result["directory"]))["packet"]
    assert doc["repository"]["diff_base"] == anchor != opts["base"]
    assert doc["source"]["diff_sha256"] == group["patch_sha256"]
    assert "src/AGENTS.md" in doc["source"]["scope"]
    assert [(c["path"], c["status"]) for c in doc["changes"]] == [("src/old.py", "D"), ("src/renamed.py", "A")]


def test_missing_slice_or_conflicting_identity_fails_closed(comparison, review, tmp_path):
    repo, directory, request = comparison
    for args in (("--slice", "s0001"), ("--from-plan", directory), ()):
        error = review("prepare", repo, "--requirements", request, "--directory", tmp_path / "bad", *args, error=True)
        assert "--from-plan" in error
    assert "Unknown" in _prepare(review, comparison, "s9999", error=True)
    for key, value in (("--repository-id", "other"), ("--comparison", "base"),
                       ("--head", json.loads((directory / "plan.json").read_bytes())["base"])):
        assert "differs" in _prepare(review, comparison, "s0001", key, value, error=True)
    assert all(not (tmp_path / path).exists() for path in ("bad", "s9999", "s0001"))


@pytest.mark.parametrize("name", ["plan.json", "plan.sha256", "interface_index.json", "slices/s0001.json", "slices/s0001.patch"])
def test_tampered_or_missing_plan_file_never_publishes(comparison, review, name):
    _, directory, _ = comparison
    path = directory / name
    path.write_bytes(path.read_bytes() + b" ")
    for _ in range(2):
        assert _prepare(review, comparison, "s0001", error=True)
        assert not (directory.parent / "s0001").exists()
        path.unlink(missing_ok=True)


def test_rewritten_plan_checksum_does_not_replace_git_verification(comparison, review):
    _, directory, _ = comparison
    doc = json.loads((directory / "plan.json").read_bytes())
    (directory / "slices").rename(directory.parent / "optional-patches")
    doc["slices"][0]["patch_sha256"] = "0" * 64
    raw = _canonical(doc)
    (directory / "plan.json").write_bytes(raw)
    (directory / "plan.sha256").write_bytes(_sha(raw).encode())
    assert "differs" in _prepare(review, comparison, "s0001", error=True)


def test_receipt_pin_reuses_analysis_and_preserves_the_exact_packet(comparison, review, tmp_path, monkeypatch):
    repo, plan, request = comparison
    original = _prepare(review, comparison, "s0001")
    pin = original["slice_binding"]["plan_sha256"]
    assert "digest mismatch" in _prepare(review, comparison, "s0002", "--plan-sha256", "0" * 64, error=True)
    assert "differs" in _prepare(review, comparison, "s0002", "--plan-sha256", pin, "--repository-id", "other", error=True)
    monkeypatch.setattr(partitions, "_dependencies", lambda *_: pytest.fail("Repeated dependency scan"))
    pinned = review("prepare", repo, "--from-plan", plan, "--slice", "s0001", "--plan-sha256", pin,
                    "--requirements", request, "--directory", tmp_path / "pinned")
    assert original["packet_sha256"] == pinned["packet_sha256"]


def _result(review, comparison, label, tmp_path):
    receipt = _prepare(review, comparison, label)
    finding = {"file": "client.py", "line": 2, "axis": "correctness", "severity": "P1",
               "summary": "Missing timeout", "fix": "Pass timeout", "trigger": "Import client"}
    record = {**receipt["slice_binding"], "findings": [finding], "boundary_notes": ["检查 timeout", "检查 timeout"]}
    path = tmp_path / f"{label}.json"
    path.write_bytes(_canonical(record))
    return path


def test_bundle_is_canonical_deduplicated_and_order_independent(comparison, review, tmp_path):
    _, plan, _ = comparison
    paths = [_result(review, comparison, label, tmp_path) for label in ("s0001", "s0002")]
    outputs = [tmp_path / "first", tmp_path / "second"]
    for output, (first, second) in zip(outputs, (paths, paths[::-1]), strict=True):
        receipt = review("bundle-slices", "--plan", plan, "--slice-result", first, "--slice-result", second, "--output", output)
        raw = (output / "bundle.json").read_bytes()
        bundle = json.loads(raw)
        assert raw == _canonical(bundle)
        assert _sha(raw) == receipt["bundle_sha256"] == (output / "bundle.sha256").read_text()
        assert bundle["coverage"] == {"expected": 2, "received": ["s0001", "s0002"], "missing": [], "complete": True}
        assert bundle["authority_effect"] == "none"
        packet_map = packets.read(tmp_path / "s0002")["packet"]["slice"]
        for key in ("interface_index", "preflight", "slices", "plan_sha256", "inventory_sha256"):
            assert bundle[key] == packet_map[key]
        for key in ("findings", "boundary_notes"):
            row, = bundle[key]
            assert row["id"] == _sha(_canonical(row["value"])) and row["slices"] == ["s0001", "s0002"]
        assert "Missing timeout" in (output / "bundle.md").read_text(encoding="utf-8")
    for path in outputs[0].iterdir():
        assert path.read_bytes() == (outputs[1] / path.name).read_bytes()
    partial = map_bundle.bundle_slices(plan, paths[:1], tmp_path / "partial")
    assert not partial["coverage"]["complete"] and partial["coverage"]["missing"] == ["s0002"]
    assert "Missing s0002" in (tmp_path / "partial/bundle.md").read_text(encoding="utf-8")
    with pytest.raises(FileExistsError):
        map_bundle.bundle_slices(plan, paths[:1], outputs[0])


def test_wrong_slice_result_never_counts_as_coverage(comparison, review, tmp_path):
    _, plan, _ = comparison
    result = _result(review, comparison, "s0001", tmp_path)
    record = json.loads(result.read_bytes())
    output = tmp_path / "out"
    with pytest.raises(ValueError, match="duplicate"):
        map_bundle.bundle_slices(plan, [result, result], output)
    second = _result(review, comparison, "s0002", tmp_path)
    second.write_bytes(_canonical({**json.loads(second.read_bytes()), "packet_sha256": record["packet_sha256"]}))
    with pytest.raises(ValueError, match="share a packet"):
        map_bundle.bundle_slices(plan, [result, second], output)
    for key, value in (("head", "0" * 40), ("base", "0" * 40), ("diff_base", "0" * 40), ("slice_id", "s0002"),
                       ("plan_sha256", "a" * 64), ("patch_sha256", "b" * 64), ("packet_sha256", "bad"),
                       ("findings", [{}]), ("boundary_notes", ["  "])):
        result.write_bytes(_canonical({**record, key: value}))
        assert review("bundle-slices", "--plan", plan, "--slice-result", result, "--output", output, error=True)
        assert not output.exists()


def test_engineering_report_exports_only_complete_slice_results(comparison, review, review_manifest, monkeypatch, tmp_path):
    repo, plan, _ = comparison
    receipt = _prepare(review, comparison, "s0001")
    out = Path(receipt["directory"])
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    manifest = review_manifest("engineering")
    options: dict = dict(source_kind="local", source_sha256=receipt["packet_sha256"], manifest=Path(manifest["path"]),
                         manifest_digest=manifest["digest"])
    finding = {"axis": "correctness", "severity": "P1", "file": "api.py", "line": 1, "trigger": "Existing caller",
               "summary": "Missing timeout", "fix": "Supply a default"}

    def native(argv, cwd, output, timeout, stdin, env, **kwargs):
        assert "get(key, timeout)" in stdin and "client.py" in stdin
        rows = [finding] if leaf == "root/correctness" else []
        response = {"findings": rows, "evidence": [], "limitations": ["Check client import"]}
        result = {"summary": "Checked", "decision": "request-changes" if rows else "approve",
                  "artifacts": {"response": json.dumps(response)}}
        Path(argv[argv.index("--output-last-message") + 1]).write_bytes(_canonical(result))
        output.mkdir()
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(processes, "run", native)
    selected = {}
    for leaf in sorted(tiering.FULL_LEAVES):
        prepared = tmp_path / leaf
        review_requests.prepare(out, **options, instance=leaf, destination=prepared, max_prompt_bytes=1_000_000)
        run = runs.run_input(state, "demo", prepared, mode="text-only", backend="codex", model="gpt-6.2-astra", effort="xhigh",
                             allow_provider_switch=True, reason="Use the deterministic fixture backend")
        assert run["status"] == "succeeded", run.get("error")
        selected[leaf] = run["id"]
    report = review_requests.report(state, "demo", out, **options, runs=selected)
    result = tmp_path / "result.json"
    result.write_bytes(_canonical(report["slice_result"]))
    summary = map_bundle.bundle_slices(plan, [result], tmp_path / "audit")
    assert summary["findings"] == summary["boundary_notes"] == 1
    assert json.loads((tmp_path / "audit/bundle.json").read_bytes())["findings"][0]["value"] == finding
    selected.popitem()
    assert "slice_result" not in review_requests.report(state, "demo", out, **options, runs=selected)


def test_prepare_input_capacity_error_points_to_autopilot_review_packet(comparison, review, review_manifest, monkeypatch, tmp_path):
    receipt = _prepare(review, comparison, "s0001")
    out = Path(receipt["directory"])
    manifest = review_manifest("engineering")

    def boom(*args, **kwargs):
        raise workflows.PromptCapacityError("exceeds limit", measured_bytes=2_000_000, limit_bytes=1_000_000)

    monkeypatch.setattr(workflows, "prepare_input_from_manifest", boom)
    with pytest.raises(workflows.PromptCapacityError) as caught:
        review_requests.prepare(
            out, source_kind="local", source_sha256=receipt["packet_sha256"],
            manifest=Path(manifest["path"]), manifest_digest=manifest["digest"],
            instance="root/correctness", destination=tmp_path / "out-in", max_prompt_bytes=1_000_000,
        )
    assert "ergora run start --review-packet" in str(caught.value)
    assert "ergora review plan" in str(caught.value)
    assert (caught.value.measured_bytes, caught.value.limit_bytes) == (2_000_000, 1_000_000)


def test_autopilot_export_slice_result_round_trips_bundle_slices(comparison, review, monkeypatch, tmp_path):
    from fixtures.autopilot_support import workspace_reply

    from ergora.agents.backend_adapters.antigravity import AntigravityBackend
    from ergora.autopilot.coordination import engine
    from ergora.autopilot.policy._types import StartOptions

    repo, plan, _ = comparison
    receipt = _prepare(review, comparison, "s0001")
    packet_dir = Path(receipt["directory"])
    state = State(tmp_path / "ap-state")
    projects.create(state, "demo", repo)
    workflows.install_preset(state, "engineering-review")
    finding = {"axis": "correctness", "severity": "P1", "file": "api.py", "line": 1, "trigger": "Existing caller",
               "summary": "Missing timeout", "fix": "Supply a default"}
    contract_gap_mode = {"gap": False}

    def agy_cmd(self, request):
        leaf = request.prompt.split("Target Leaf: ", 1)[1].split()[0]
        is_correctness = leaf in ("root/correctness", "root/correctness-and-tests")
        rows = [finding] if is_correctness else []
        body = {"findings": rows, "evidence": ["api.py:1"], "limitations": ["Check client import"]}
        if contract_gap_mode["gap"] and is_correctness:
            body["decision"] = "request-changes"
        payload = {"summary": "Checked", "decision": "request-changes" if rows else "approve",
                   "artifacts": {"response": json.dumps(body)}}
        return workspace_reply(request, payload, repo_path="api.py")

    monkeypatch.setattr(AntigravityBackend, "command", agy_cmd)
    cfg = {
        "schema_version": 1, "project": "demo", "workflow": "engineering-review",
        "budget": {"wall_seconds": 300, "max_rounds": 1, "max_concurrency": 2},
        "routing": {"allow_provider_switch": True, "backend_reason": "test fixture",
                    "backend": "antigravity-cli", "model": "gemini-4-neon-xhigh"},
        "goal": "Review slice s0001", "auto_accept": False,
    }
    started = engine.start_run(state, raw_config=cfg, options=StartOptions(review_packet=packet_dir))
    assert started["status"] == "awaiting_acceptance", started.get("stop_reason")
    assert "slice_binding" in started["initial_context"]["review_packet"]
    exported = engine.export_slice_result(state, started["run_id"])
    result_file = tmp_path / "ap-slice-result.json"
    result_file.write_bytes(_canonical(exported))
    summary = map_bundle.bundle_slices(plan, [result_file], tmp_path / "ap-audit")
    assert summary["findings"] == 1 and summary["boundary_notes"] >= 1
    assert json.loads((tmp_path / "ap-audit/bundle.json").read_bytes())["findings"][0]["value"] == finding

    # Contract gap run must be refused.
    contract_gap_mode["gap"] = True
    gapped = engine.start_run(state, raw_config=cfg, options=StartOptions(review_packet=packet_dir))
    with pytest.raises(ValueError, match="contract gap"):
        engine.export_slice_result(state, gapped["run_id"])

    # Non-slice run (no slice_binding) must be refused.
    plain = {**started, "initial_context": {**started["initial_context"], "review_packet": {"packet_sha256": "0" * 64}}}
    monkeypatch.setattr(engine, "inspect_run", lambda *a, **kw: plain)
    with pytest.raises(ValueError, match="slice_binding"):
        engine.export_slice_result(state, started["run_id"])


def test_advisory_skill_and_large_scope_hint(tmp_path):
    packet = {"changes": [{"path": f"src/module{i}/app.py"} for i in range(30)], "source": {"diff": ""}}
    plan, diagnostics = tiering.select_review_plan(packet, review_tier="small")
    assert plan["tier"] == "small"
    notice, = [row for row in diagnostics if row["code"] == "review_large_multimodule_scope"]
    assert notice["severity"] == "info"
    _assert_hint(notice["message"])
    name = "ergora-subsystem-audit"
    assert all(name in preset["available_shared_skills"] for preset in workflows.presets())
    workflows.stage_leaf_skills(tmp_path / "skills", {"root/architecture": [name]}, indexed_leaves={"root/architecture"})
    skill, = tmp_path.rglob("SKILL.md")
    assert "zero findings" in skill.read_text(encoding="utf-8")
    subprocess.run([sys.executable, "scripts/dev/sync_presets.py", "--check"], check=True)


def test_large_plan_bounds_signatures_without_misreporting_skipped_sources(tmp_path, review):
    repo, _, options = make_packet_source(tmp_path)
    base = options["head"]
    for index in range(505):
        (repo / f"extra{index:03d}.py").write_bytes(b"def run(): pass\n")
    (repo / "src/train.py").write_bytes(b"def invalid(:\n")
    packet_git(repo, "add", ".")
    head = packet_commit(repo, "large candidate")
    plan = tmp_path / "large"
    partitions.plan(repo, partitions.ReviewRange("project", base, head), destination=plan)
    receipt = _prepare(review, (repo, plan, options["requirements"]), "s0001")
    doc = packets.read(Path(receipt["directory"]))["packet"]
    index = doc["slice"]["interface_index"]
    assert len(doc["changes"]) == 20 and receipt["preflight"]["aggregate"]["changed_files"] == 506
    assert index["api_skipped"] == 1
    sample = index["api_changes"]
    assert 0 < len(sample["items"]) == 505 - sample["omitted"] < 505
    assert all(row["change"] == "added" for row in sample["items"])


def test_shared_map_requires_sibling_read_grants_even_when_spilled(tmp_path, comparison, review):
    receipt = _prepare(review, comparison, "s0001")
    packet = Path(receipt["directory"])
    entries, _ = _snapshots._snapshot_review_packet(packet)
    shared, = [entry for entry in entries if entry["name"].endswith("-slice.json")]
    restricted = ["definitions", "workspace/api.py"]
    projection = _projections.LeafProjection(mode="default")
    for entry in (shared, _snapshots._register_spilled_evidence(shared, tmp_path / "spill", 0)):
        for grants, allowed in ((restricted, False), (["workspace"], True)):
            leaf = {"path": "root/review", "permissions": {"read": grants}}
            assert _projections.attachment_entry_visible_for_leaf({}, leaf, entry, projection=projection) is allowed
    state, _, original = make_restricted_composition_prepared(tmp_path)(permission=("read", restricted))
    grant = workflows.inspect_input(original)["request"]["grant"]
    manifest = workflows.prepare_manifest(state.root, "structure-review", "1.0.0", grant, tmp_path / "manifest")
    with pytest.raises(ValueError, match="read ceiling: client.py"):
        review_requests.prepare(packet, source_kind="local", source_sha256=receipt["packet_sha256"],
                                manifest=Path(manifest["path"]), manifest_digest=manifest["digest"],
                                instance="root/review", destination=tmp_path / "denied", max_prompt_bytes=1_000_000)


def test_suppressed_text_stays_reviewable_and_file_replacement_is_exact(tmp_path, review):
    repo, _, opts = make_packet_source(tmp_path)
    (repo / ".gitattributes").write_bytes(b"*.py -diff\n")
    (repo / "config.toml").unlink()
    (repo / "config.toml").mkdir()
    (repo / "config.toml/default.py").write_bytes(b"print(1)\n" * 401)
    packet_git(repo, "add", "-A")
    head = packet_commit(repo, "replace file with directory")
    plan = tmp_path / "plan"
    selection = partitions.ReviewRange("project", opts["head"], head)
    partitions.plan(repo, selection, destination=plan, max_files=1, emit_slices=True)
    _, shared = partitions.read_plan(plan)
    for label, (path,) in shared["slices"].items():
        receipt = _prepare(review, (repo, plan, opts["requirements"]), label)
        doc = packets.read(Path(receipt["directory"]))["packet"]
        assert doc["source"]["scope"] == sorted({"AGENTS.md", path})
        if path.endswith(".py"):
            patch = (plan / f"slices/{label}.patch").read_bytes()
            assert b"GIT binary patch" in patch
            assert receipt["slice_binding"]["patch_sha256"] == _sha(patch)
            assert "+print(1)" in doc["source"]["diff"]
            assert tiering.analyze_packet_scope(doc)["changed_lines"] == 401
            assert tiering.select_review_plan(doc)[0]["tier"] == "full"
