"""Advisory sibling discovery uses published cases, independently of Tier-1 applicability."""

import hashlib
import json
import sys
from datetime import UTC, datetime, timedelta

import pytest
from fixtures.autopilot_support import REVIEW_CONFIG, prepare_review_inputs
from fixtures.review_support import make_packet_source

from ergora.autopilot.coordination import engine
from ergora.autopilot.inputs import _grants, _views
from ergora.autopilot.prompts import _task_context, _tasks
from ergora.autopilot.state import _projections, _store
from ergora.configuration import projects
from ergora.definitions import evidence_report
from ergora.improvement import lessons, memory, shared_cases
from ergora.review import packets, tiering
from ergora.storage.artifacts import LocalReadOnlyArtifactStore
from ergora.storage.state import State, resolve_home

_WARNING = "causal_conv1d_fn is falling back"
_OBSERVED = "[rank17 07:57:11] causal_conv1d_fn is falling back..."
_NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(shared_cases, "now", lambda: _NOW.isoformat())
    root = tmp_path / "authorized"
    root.mkdir()
    return root


def _publish(library, name, *, project="Encoder", revision=1, environment="H100", **updates):
    meta = {"id": name, "revision": revision, "title": "Convolution fallback", "aliases": ["conv1d"],
            "error_signatures": [_WARNING], "status": "verified",
            "sources": [{"uri": "runs/private-trajectory", "revision": "e" * 64}],
            "expires_at": (_NOW + timedelta(days=1)).isoformat(),
            "applicability": {"project": project, "technology": "torch", "versions": ["2.7"], "environment": environment},
            **updates}
    draft = library.parent / "case.md"
    draft.write_text("---\n" + json.dumps(meta, ensure_ascii=False) + "\n---\nRaw trajectory. Certified 3.81x gain.\n",
                     encoding="utf-8")
    digest = hashlib.sha256(draft.read_bytes()).hexdigest()
    return shared_cases.publish(library, draft, revision - 1, sha256=digest)["record"]


@pytest.mark.parametrize(("message", "stable"), [
    (_OBSERVED, _WARNING),
    ("[rank6] `causal_conv1d_fn` is falling back", _WARNING),
    ("'causal_conv1d_fn' is falling back", _WARNING),
    ("[rank_17 07:57:11] OutOfMemoryError", "OutOfMemoryError"),
    ("[rank: 2][PID=935] 2026-12-17T06:22:01.001Z FusedQKRMSNorm 0x1234abcd /tmp/test/file.py:101 cu_seq_lens_q",
     "FusedQKRMSNorm cu_seq_lens_q"),
    ("rank 12, pid:555 2026-12-17 02:03:44,122 torch.cuda.OutOfMemoryError", "torch.cuda.OutOfMemoryError"),
    ("[local_rank=3] kernel at 0xDEAD and /var/tmp/run-4/trace 128 tokens", "kernel at and 128 tokens"),
    ("global-rank:32 [07:59:32] cu_seq_lens_q (pid 2048)", "cu_seq_lens_q"),
    ("rank17 03:12:12.123 0x0123 /tmp/w-1", ""),
])
def test_signature_removes_runtime_noise_but_keeps_case_and_operative_digits(message, stable):
    assert shared_cases.normalize_diagnostic_signature(message) == stable


@pytest.mark.parametrize("revision", [True, 0, -1, 1.0, "1", shared_cases.MAX_REVISION + 1])
def test_sibling_uri_requires_bounded_integer_revision(revision):
    with pytest.raises(ValueError, match="revision"):
        shared_cases.sibling_resource_uri({"case_id": "case", "revision": revision})


def test_sibling_grant_requires_verified_case_and_unique_authenticated_markdown(library, tmp_path):
    record = _publish(library, "pending", status="unresolved")
    with pytest.raises(ValueError, match="verified"):
        _grants.freeze_sibling(tmp_path, library, {"case_id": "pending", "revision": 1, "sha256": record["sha256"]})
    _publish(library, "ready")
    pointer, = shared_cases.sibling_pointers(library, error_signatures=[_OBSERVED])
    frozen = _grants.freeze_sibling(tmp_path, library, pointer)
    for invalid in ([None], [{"sha256": "A" * 64}], [{**frozen, "sha256": "a" * 63}], [frozen, frozen],
                    [{**frozen, "handle": {**frozen["handle"], "media_type": "text/plain"}}]):
        with pytest.raises(ValueError):
            _grants.sibling_grants(tmp_path, invalid)


def test_sibling_grants_follow_attempt_across_rounds_and_legacy_dispatch(library, tmp_path):
    run, leaf = _prompt_run(tmp_path)
    node = run["node_states"][leaf["path"]]
    original, current = [], []
    for revision, target in enumerate((original, current), 1):
        _publish(library, "ready", revision=revision)
        pointer, = shared_cases.sibling_pointers(library, error_signatures=[_OBSERVED])
        target.append(_grants.freeze_sibling(tmp_path, library, pointer))
    node.update(status="dispatched", last_run_id="current", sibling_pointers=current)
    run["round"] = 2
    assert _grants.sibling_pointers(run, node, "current") == current
    assert not _grants.sibling_pointers(run, node, "original")
    node["status"] = "completed"
    assert _grants.sibling_pointers(run, node, "current") == current
    assert not _grants.sibling_pointers(run, node, "original")
    run["dispatched_siblings_by_attempt"] = {"original": original, "current": current, "empty": []}
    for attempt, expected in (("original", original), ("current", current), ("empty", [])):
        grant, _ = _views.leaf_read_grants(tmp_path, run, leaf, attempt_run_id=attempt, verify=True)
        assert (grant or {}) == _grants.sibling_grants(tmp_path, expected)


def test_exact_warning_recalls_encoder_before_hardware_keyword_hits_without_claims(library):
    _publish(library, "a-nearby", aliases=["causal_conv1d_fn"], error_signatures=["causal_conv1d_fn is falling back slowly"])
    original = _publish(library, "encoder-case", environment="A100")
    _publish(library, "same-track", project="Policy")
    pointers = shared_cases.sibling_pointers(library, query_text="Convolution fallback", error_signatures=[_OBSERVED],
                                             hardware="H100", exclude_project="policy", exclude_case_id="same-track")
    assert [row["case_id"] for row in pointers] == ["encoder-case", "a-nearby"]
    first = pointers[0]
    assert first["match"] == "error_signature" and first["sha256"] == original["sha256"]
    assert first["revision"] == 1 and first["uri"] == "shared-case://encoder-case/1"
    rendered = shared_cases.render_sibling_pointers(pointers)
    assert f"[ADVISORY ONLY] shared-case://encoder-case/1 sha256={original['sha256']}" in rendered
    assert "causal_conv1d_fn" in rendered
    for forbidden in ("trajectory", "Certified", "3.81", "runs/", "verified", "rank17"):
        assert forbidden not in rendered and forbidden not in json.dumps(pointers)
    assert shared_cases.show(library, "encoder-case", revision=1, sha256=first["sha256"])["record"] == {
        **original, "applicability_match": {"status": "unknown", "missing": ["project", "technology", "environment", "version"],
                                            "mismatched": []}}


def test_same_project_warning_with_explanation_prefers_exact_sibling_signature(library):
    _publish(library, "causal-conv1d-hf-wrapper-fallback", project="training")
    _publish(library, "partial", project="training", error_signatures=["conv1d_fn is falling back"])
    warning = "[rank0] Warning: `causal_conv1d_fn` is falling back to a slow implementation"
    first, second = shared_cases.sibling_pointers(library, error_signatures=[warning], exclude_project="training")
    assert first["case_id"] == "causal-conv1d-hf-wrapper-fallback" and first["match"] == "error_signature"
    assert second["match"] == "mechanism"


def test_mechanism_recall_ignores_generic_prose_but_preserves_symbols_and_exact_signatures(library):
    generic = "opt is with the for and from run use fix add new all set get to of cli abc 123"
    _publish(library, "generic", title=generic, aliases=["xy", "x_y"], error_signatures=["IO"])
    assert not shared_cases.sibling_pointers(library, query_text=generic.upper())
    for symbol in ("`xy`", "x_y"):
        row, = shared_cases.sibling_pointers(library, query_text=symbol)
        assert row["keyword"] == symbol.strip("`") and row["match"] == "mechanism"
    row, = shared_cases.sibling_pointers(library, error_signatures=["IO"])
    assert row["match"] == "error_signature" and row["keyword"] == "IO"
    _publish(library, "numeric", title="Router failure", error_signatures=["404"])
    row, = shared_cases.sibling_pointers(library, query_text="Router", error_signatures=["404"])
    assert row["match"] == "error_signature" and row["keyword"] == "Router"
    _publish(library, "encoder-case")
    for symbol in ("causal_conv1d_fn", "`causal_conv1d_fn`"):
        row, = shared_cases.sibling_pointers(library, query_text=f"fix {symbol} with opt")
        assert row["keyword"] == "causal_conv1d_fn" and row["match"] == "mechanism"


def test_environment_ranking_then_id_and_latest_revision_are_deterministic(library):
    for name, environment in (("z-peer", "linux H100"), ("a-other", "linux A100"), ("b-peer", "linux H100")):
        _publish(library, name, environment=environment, error_signatures=[], aliases=["FusedQKRMSNorm"])
    latest = _publish(library, "z-peer", revision=2, environment="linux H100", error_signatures=[], aliases=["FusedQKRMSNorm"])
    rows = shared_cases.sibling_pointers(library, query_text="FusedQKRMSNorm", hardware="H100")
    assert [row["case_id"] for row in rows] == ["b-peer", "z-peer", "a-other"]
    assert rows[1]["revision"] == 2 and rows[1]["sha256"] == latest["sha256"]
    assert rows[:1] == shared_cases.sibling_pointers(library, query_text="FusedQKRMSNorm", limit=1, hardware="H100")
    assert not shared_cases.sibling_pointers(library, query_text="unrelated", hardware="H100")
    assert not shared_cases.sibling_pointers(library, error_signatures=["[rank5 01:02:03]"])


def test_only_active_verified_latest_revisions_in_the_selected_library_are_visible(library):
    _publish(library, "expired", expires_at=_NOW.isoformat())
    _publish(library, "unverified", status="unresolved")
    _publish(library, "withdrawn")
    _publish(library, "withdrawn", revision=2, status="withdrawn")
    _publish(library, "active", expires_at=None)
    other = library.parent / "different"
    other.mkdir()
    _publish(other, "wrong-library")
    rows = shared_cases.sibling_pointers(library, error_signatures=[_OBSERVED])
    assert [row["case_id"] for row in rows] == ["active"]
    frozen = shared_cases.render_sibling_pointers(rows)
    _publish(library, "active", revision=2, status="withdrawn")
    assert shared_cases.render_sibling_pointers(rows) == frozen
    assert not shared_cases.sibling_pointers(library, error_signatures=[_OBSERVED])


def test_budget_counts_utf8_and_newlines_and_never_cuts_a_reference(library):
    symbol = "卷积回退路径"
    for name in ("z", "d", "c", "a", "b"):
        _publish(library, name, error_signatures=[symbol])
    rows = shared_cases.sibling_pointers(library, query_text=symbol, limit=50, max_bytes=4096)
    assert [item["case_id"] for item in rows] == ["a", "b", "c"]
    rendered = shared_cases.render_sibling_pointers(rows * 2, max_bytes=4096)
    lines = rendered.splitlines()
    assert len(lines) == 3 and len(rendered.encode()) <= 600
    assert all(symbol in line and line.endswith("verify locally)") for line in lines)
    two_lines = "\n".join(lines[:2])
    exact = len(two_lines.encode())
    assert shared_cases.render_sibling_pointers(rows, max_bytes=exact) == two_lines
    assert shared_cases.render_sibling_pointers(rows, max_bytes=exact - 1) == lines[0]
    assert shared_cases.sibling_pointers(library, query_text=symbol, max_bytes=exact - 1) == rows[:1]
    assert not shared_cases.sibling_pointers(library, query_text=symbol, max_bytes=len(lines[0].encode()) - 1)
    assert not shared_cases.sibling_pointers(library, query_text=symbol, limit=0)
    with pytest.raises(ValueError, match="Invalid pinned"):
        shared_cases.render_sibling_pointers([{**rows[0], "keyword": "line\ninjection"}])


def test_long_ids_fit_only_whole_pointers_within_the_hard_cap(library):
    for letter in "abc":
        _publish(library, letter * 64)
    rows = shared_cases.sibling_pointers(library, error_signatures=[_OBSERVED], max_bytes=1000)
    assert len(rows) == 2
    text = shared_cases.render_sibling_pointers(rows)
    assert text.count("[ADVISORY ONLY]") == 2 and len(text.encode()) <= 600


def test_tier_one_stays_revision_and_project_bound_for_the_same_published_atomic_lesson(library):
    scope = {"project": "Encoder", "repo_identity": "encoder", "commit": "a" * 40,
             "applicability": {"workflow": "training@1", "platform": "H100"}}
    source = {"uri": "runs/timing", "revision": "e" * 64}
    card = {"category": "failure_signature", "repo_scope": scope, "evidence_sha256": source["revision"],
            "run_id": "original", "terminal_at": _NOW.isoformat(), "error_signature": _WARNING}
    document = {"status": "active", "source": source, "id": memory.lesson_id(scope["project"], card),
                "project": scope["project"], "expires_at": (_NOW + timedelta(days=2)).isoformat(),
                "text": "---\n" + json.dumps(card) + "\n---\nInspect convolution dispatch."}
    draft = library.parent / "lesson.md"
    draft.write_text(shared_cases.lesson_draft(document), encoding="utf-8")
    shared_cases.publish(library, draft, 0, sha256=hashlib.sha256(draft.read_bytes()).hexdigest())
    assert len(list(shared_cases.applicable_lesson_cards(library, scope, _NOW))) == 1
    for change in ({"project": "Policy"}, {"commit": "b" * 40}, {"repo_identity": "other"}):
        target = {**scope, **change}
        assert not memory.lesson_applies(scope, target)
        assert not list(shared_cases.applicable_lesson_cards(library, target, _NOW))
    advisory, = shared_cases.sibling_pointers(library, query_text=_OBSERVED, exclude_project="Policy")
    assert advisory["case_id"] == document["id"]


def _prompt_run(workspace, *, name="develop", role="implementer", projection=None, workflow="ergora-dev-loop"):
    writer = role == "implementer"
    path = "root/" + name
    leaf = {"path": path, "short_path": name, "role": role, "depends_on": [],
            "permissions": {"read": ["workspace", "definitions"], "write": ["workspace"] if writer else [],
                            "shell": writer, "network": []}}
    extra = {"leaf_projections": {path: projection}} if projection else {}
    return {
        "project": "Policy", "round": 1, "run_id": "case-prompt",
        "projection_policy": _projections.PROJECTION_POLICY_V1,
        "workflow": {"id": workflow}, "leaves": [leaf], "node_states": {path: {}},
        "config": {"workspace_dir": str(workspace), "mode": "task-mcp", "inputs": {"extra": extra},
                   "budget": {"max_rounds": 3}},
        "admission": {"routes": [{"path": path, "tool": "codex"}]},
        "initial_context": {"goal": "Check dispatch", "task_text": "", "task_file": None, "extra": extra,
                            "context_files": [{"source": "worker.log", "text": _OBSERVED}],
                            "recalled_lessons": {"handles": [{}], "text": "PRIVATE TIER ONE"}},
    }, leaf


@pytest.mark.parametrize("source", ["home", "ergora_home", "explicit", "disabled", "scope"])
def test_writer_freezes_default_library_from_original_warning_and_replays_without_live_lookup(
    library, tmp_path, monkeypatch, source,
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ERGORA_HOME", raising=False)
    home = tmp_path / ".ergora" if source == "home" else tmp_path / "custom-home"
    home.mkdir()
    if source != "home":
        monkeypatch.setenv("ERGORA_HOME", str(home))
    root = home / "shared-cases"
    root.mkdir()
    run, leaf = _prompt_run(tmp_path)
    extra = run["initial_context"]["extra"]
    if source in ("explicit", "scope"):
        run["initial_context"]["repo_scope"] = {"shared_library": str(library if source == "scope" else root)}
        if source == "explicit":
            extra["shared_library"] = str(library)
        _publish(root, "ignored")
        root = library
    elif source == "disabled":
        extra["shared_library"] = False
    _publish(root, "self", project="Policy")
    for case in ("one", "two", "three", "four"):
        _publish(root, case)
    _task_context.freeze_actor_context(run, leaf, tmp_path, state_root=resolve_home())
    frozen = run["node_states"][leaf["path"]]["sibling_pointers"]
    task = _tasks.build_leaf_task(run, leaf).content.decode()
    assert "PRIVATE TIER ONE" in task
    assert "advisory_observations" not in task and "0..EOF" not in task and "incumbent" not in task
    assert "ignored" not in task
    if source == "disabled":
        assert not frozen and "[ADVISORY ONLY]" not in task
        return
    assert len(frozen) == 3 and all(row["match"] == "error_signature" for row in frozen)
    assert "read(path='advisory/shared-cases/self/1.md')" in task and "shared-case://" not in task
    lines = "\n".join(line for line in task.splitlines() if "[ADVISORY ONLY]" in line)
    assert lines == shared_cases.render_sibling_pointers(frozen) and len(lines.encode()) <= 600
    assert "Raw trajectory" not in task and "3.81x" not in task
    run["dispatched_siblings_by_attempt"] = {"original": frozen}
    _publish(root, frozen[0]["case_id"], revision=2, status="withdrawn")
    monkeypatch.setattr(shared_cases, "sibling_pointers", lambda *a, **kw: pytest.fail("live recall on replay"))
    assert _tasks.build_leaf_task(run, leaf).content.decode() == task
    run["node_states"][leaf["path"]].clear()
    replay = _task_context.shared_task_prefix(run, leaf["path"], dispatch_round=1, attempt_run_id="original")
    assert lines.encode() in replay


@pytest.mark.parametrize("ambient_env", [False, True])
def test_explicit_state_home_never_recalls_ambient_cases(library, tmp_path, monkeypatch, ambient_env):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ERGORA_HOME", raising=False)
    ambient = tmp_path / ".ergora"
    if ambient_env:
        monkeypatch.setenv("ERGORA_HOME", str(ambient))
    (ambient / "shared-cases").mkdir(parents=True)
    _publish(ambient / "shared-cases", "ambient")
    state = State(tmp_path / "selected")
    run, leaf = _prompt_run(tmp_path)
    _task_context.freeze_actor_context(run, leaf, tmp_path, state_root=state.root)
    assert not run["node_states"][leaf["path"]]["sibling_pointers"]
    local = state.root / "shared-cases"
    local.mkdir()
    _publish(local, "local")
    _task_context.freeze_actor_context(run, leaf, tmp_path, state_root=state.root)
    row, = run["node_states"][leaf["path"]]["sibling_pointers"]
    assert row["case_id"] == "local"


def test_invalid_optional_library_does_not_block_writer_or_hide_evidence_corruption(tmp_path, caplog):
    run, leaf = _prompt_run(tmp_path)
    ctx = run["initial_context"]
    ctx["extra"]["shared_library"] = str(tmp_path)
    bad = tmp_path / "cases/broken/1"
    bad.mkdir(parents=True)
    (bad / "case.md").write_text("missing controlled metadata")
    _task_context.freeze_actor_context(run, leaf, tmp_path, state_root=tmp_path)
    assert run["node_states"][leaf["path"]]["sibling_pointers"] == []
    assert "Shared case advice unavailable" in caplog.text
    ctx["context_files"] = [{"source": "worker.log", "uri": "context/0000", "handle": {}}]
    with pytest.raises(ValueError, match="frozen source"):
        _task_context.freeze_actor_context(run, leaf, tmp_path, state_root=tmp_path)


@pytest.mark.skipif(sys.platform != "linux", reason="Task MCP requires Linux no-follow descriptors")
@pytest.mark.parametrize("damage", ["drift", "link", "ancestor", "oversize"])
def test_case_changed_between_selection_and_freeze_is_never_granted(library, tmp_path, damage):
    _publish(library, "encoder-case")
    pointer, = shared_cases.sibling_pointers(library, error_signatures=[_OBSERVED])
    path = library / "cases/encoder-case/1/case.md"
    if damage == "drift":
        path.write_bytes(path.read_bytes().replace(b"3.81", b"9.99"))
    elif damage == "link":
        path.unlink()
        path.symlink_to(tmp_path / "case.md")
    elif damage == "ancestor":
        (tmp_path / "alias").symlink_to(tmp_path, target_is_directory=True)
        library = tmp_path / "alias" / library.name
    else:
        path.write_bytes(b"x" * (shared_cases.MAX_MARKDOWN_BYTES + 1))
    with pytest.raises((ValueError, OSError)):
        _grants.freeze_sibling(tmp_path, library, pointer)
    assert not (tmp_path / "artifacts/shared-cases").exists()


def test_visible_diagnostic_keeps_short_backtick_symbol_without_matching_log_level(library, tmp_path):
    _publish(library, "symbol", aliases=["xy"], error_signatures=[])
    _publish(library, "unrelated", title="Compiler warning", error_signatures=[])
    run, leaf = _prompt_run(tmp_path)
    run["initial_context"]["extra"]["shared_library"] = str(library)
    run["initial_context"]["context_files"][0]["text"] = "WARNING: `xy`"
    _task_context.freeze_actor_context(run, leaf, tmp_path, state_root=tmp_path)
    row, = run["node_states"][leaf["path"]]["sibling_pointers"]
    assert row["case_id"] == "symbol" and row["keyword"] == "xy"


def test_sibling_lookup_uses_only_visible_original_task_file(library, tmp_path):
    _publish(library, "encoder-case")
    run, leaf = _prompt_run(tmp_path)
    ctx = run["initial_context"]
    ctx.update(context_files=[], task_file={"source": "trace.txt", "text": _OBSERVED})
    ctx["extra"]["shared_library"] = str(library)
    _task_context.freeze_actor_context(run, leaf, tmp_path, state_root=tmp_path)
    row, = run["node_states"][leaf["path"]]["sibling_pointers"]
    assert row["match"] == "error_signature"
    ctx["extra"]["attachment_scopes"] = {"trace.txt": {"audience": ["operator"]}}
    _task_context.freeze_actor_context(run, leaf, tmp_path, state_root=tmp_path)
    assert not run["node_states"][leaf["path"]]["sibling_pointers"]


def test_sibling_lookup_uses_sealed_spilled_log_and_respects_attachment_policy(library, tmp_path):
    _publish(library, "encoder-case")
    run, leaf = _prompt_run(tmp_path)
    ctx = run["initial_context"]
    ctx["extra"]["shared_library"] = str(library)
    root = tmp_path / "artifacts/context"
    root.mkdir(parents=True)
    (root / "0000").write_text("INFO unrelated\n" * 5000 + "WARNING: " + _OBSERVED + "\n", encoding="utf-8")
    (root / "0000").chmod(0o400)
    handle = LocalReadOnlyArtifactStore().register(
        root, "0000", block_table_dir=root.parent / "blocks", sealed_readonly=True,
        media_type="text/plain", provenance={"source": "worker.log"},
    )
    ctx["context_files"] = [{"source": "worker.log", "uri": "context/0000", "handle": handle, "preview": "INFO unrelated"}]
    _task_context.freeze_actor_context(run, leaf, tmp_path, state_root=tmp_path)
    row, = run["node_states"][leaf["path"]]["sibling_pointers"]
    assert row["match"] == "error_signature" and row["case_id"] == "encoder-case"
    leaf["permissions"]["read"] = ["definitions"]
    _task_context.freeze_actor_context(run, leaf, tmp_path, state_root=tmp_path)
    assert not run["node_states"][leaf["path"]]["sibling_pointers"]


@pytest.mark.parametrize(("media", "position", "expected"), [
    ("text/plain; charset=utf-8", "head", True),
    ("application/x-ndjson", "tail", True),
    ("text/plain", "middle", False),
    ("application/octet-stream", "head", False),
])
def test_sibling_lookup_samples_sealed_text_and_skips_binary(library, tmp_path, monkeypatch, media, position, expected):
    _publish(library, "encoder-case")
    run, leaf = _prompt_run(tmp_path)
    ctx = run["initial_context"]
    ctx["extra"]["shared_library"] = str(library)
    root = tmp_path / "artifacts/context"
    root.mkdir(parents=True)
    noise = "INFO unrelated\n" * 50000
    log = noise.join("WARNING: " + _OBSERVED + "\n" if part == position else "" for part in ("head", "middle", "tail"))
    (root / "0000").write_text(log, encoding="utf-8")
    (root / "0000").chmod(0o400)
    handle = LocalReadOnlyArtifactStore().register(
        root, "0000", block_table_dir=root.parent / "blocks", sealed_readonly=True,
        media_type=media, provenance={"source": "worker.log"},
    )
    ctx["context_files"] = [{"source": "worker.log", "uri": "context/0000", "handle": handle}]
    original = LocalReadOnlyArtifactStore.read_slice

    def read_sample(store, artifact, **kwargs):
        assert media != "application/octet-stream"
        assert kwargs["max_bytes"] < artifact["size_bytes"]
        return original(store, artifact, **kwargs)

    monkeypatch.setattr(LocalReadOnlyArtifactStore, "read_slice", read_sample)
    _task_context.freeze_actor_context(run, leaf, tmp_path, state_root=tmp_path)
    assert bool(run["node_states"][leaf["path"]]["sibling_pointers"]) is expected


@pytest.mark.parametrize(("workflow", "name", "role", "mode"), [
    ("engineering-review", "correctness", "reviewer", None),
    *((workflow, "review", "reviewer", "reviewer_factual_manifest")
      for workflow in ("dev-loop", "troubleshoot-loop", "template-forge", "training-optimization-loop",
                       "training-optimization-fork")),
    ("training-optimization-fork", "propose", "experiment-planner", "blind_problem_brief"),
    ("evidence-report", "author", "inspector", None),
    ("evidence-report", "author", "implementer", None),
    ("design-council", "critic-a", "inspector", "reviewer_factual_manifest"),
    ("design-council", "critic-b", "inspector", "reviewer_factual_manifest"),
    ("offline-grading", "grader", "inspector", None),
])
def test_mode_a_openings_never_receive_lessons_pointers_or_workbench(library, tmp_path, monkeypatch, workflow, name, role, mode):
    run, leaf = _prompt_run(tmp_path, workflow="ergora-" + workflow, name=name, role=role, projection=mode)
    if workflow == "evidence-report":
        leaf["response_contract"] = evidence_report.EVIDENCE_REPORT_CONTRACT
    extra = run["initial_context"]["extra"]
    extra.update(shared_library=str(library), nested={"recalled_lessons": "LEAK", "sibling_pointers": "LEAK"})
    _publish(library, "encoder-case")
    pointer, = shared_cases.sibling_pointers(library, error_signatures=[_OBSERVED])
    run["node_states"][leaf["path"]]["sibling_pointers"] = [_grants.freeze_sibling(tmp_path, library, pointer)]
    monkeypatch.setattr(shared_cases, "sibling_pointers", lambda *a, **kw: pytest.fail("unexpected recall for blind leaf"))
    _task_context.freeze_actor_context(run, leaf, tmp_path, state_root=tmp_path)
    _tasks.freeze_host_workbench(run, leaf)
    task = _tasks.build_leaf_task(run, leaf).content.decode()
    assert _views.leaf_read_grants(tmp_path, run, leaf) == (None, None)
    for hidden in ("PRIVATE TIER ONE", "LEAK", "shared-case://", "advisory/shared-cases", "[ADVISORY ONLY]", str(library), "PATH present"):
        assert hidden not in task
    assert "host_workbench" not in run["admission"]
    if mode == "reviewer_factual_manifest" or workflow == "design-council":
        assert _projections.REVIEWER_MANIFEST_HEADING in task
        assert _OBSERVED in task


@pytest.mark.skipif(sys.platform != "linux", reason="Linux reviewer and report routes")
@pytest.mark.parametrize("workflow", ["engineering-review", "evidence-report"])
def test_packet_dispatch_excludes_backend_private_lessons_from_all_readers(tmp_path, monkeypatch, workflow):
    repo, _, options = make_packet_source(tmp_path)
    packet = tmp_path / "packet"
    packets.prepare(repo, destination=packet, **options)
    state = State(tmp_path / "state")
    projects.create(state, REVIEW_CONFIG["project"], repo)
    private = "BACKEND_PRIVATE_LESSON"
    bundle = {"text": private, "handles": [{"backend": "codex", "text_span": [0, len(private)]}]}
    monkeypatch.setattr(lessons, "recall_lessons", lambda *a, **kw: bundle)
    monkeypatch.setattr(shared_cases, "sibling_pointers", lambda *a, **kw: pytest.fail("reader queried the library"))
    run = engine.start_run(state, raw_config={**REVIEW_CONFIG, "workflow": workflow, "mode": "text-only"},
                           options=engine.StartOptions(review_packet=packet, auto_advance=False))
    assert "recalled_lessons" not in run["initial_context"]
    tickets = prepare_review_inputs(state, run)
    if workflow == "engineering-review":
        assert {ticket.leaf["path"] for ticket in tickets} == tiering.COMPACT_LEAVES
        assert len({ticket.task_text.partition("End Operator Evidence")[0] for ticket in tickets}) == 1
    else:
        assert len(tickets) == 1 and tickets[0].evidence_report
    _, cold = _store.load_run_state(State(state.root), run["run_id"])
    for ticket in tickets:
        assert "operator supplied check output" in ticket.task_text
        assert private not in ticket.task_text and "[ADVISORY ONLY]" not in ticket.task_text
        attempt = _tasks.OpeningAttempt(ticket.round_num, ticket.agent_run_id)
        _tasks.verify_leaf_task_prefix(ticket.task_text.encode(), cold, ticket.leaf, attempt, [])


def test_factual_writer_keeps_its_grant_and_budget_without_private_history(tmp_path):
    run, leaf = _prompt_run(tmp_path, projection="reviewer_factual_manifest")
    run["admission"]["host_workbench"] = {"tools": {"rg": True}}
    run["node_states"][leaf["path"]].update(
        campaign_time={"effective_leaf_seconds": 54, "capture_teardown_reserve_seconds": 6},
        retry_context={"round": 1, "previous_run_id": "failed-attempt", "reason": "timeout"},
    )
    drop = tmp_path / "results"
    task = _tasks.build_leaf_task(run, leaf, round_evidence_dir=drop).content
    assert _projections.REVIEWER_MANIFEST_HEADING.encode() in task
    assert b"effective_leaf_seconds=54.000" in task and b"capture_teardown_reserve_seconds=6.000" in task
    assert str(drop).encode() in task and b"Retry Context:" in task
    assert b"PRIVATE TIER ONE" not in task and b"PATH present" not in task
    _tasks.verify_leaf_task_prefix(task, run, leaf, 1, [])


def test_council_inspectors_keep_factual_inputs_and_cannot_downgrade_to_unfiltered_context(tmp_path):
    run, critic = _prompt_run(tmp_path, name="critic-a", role="inspector", workflow="ergora-design-council")
    run["admission"]["preset_leaf_projections"] = {critic["path"]: _projections.PROJECTION_REVIEWER_FACTUAL}
    extra = run["initial_context"]["extra"]
    extra["author_narrative"] = "Author preference"
    extra["advisory_observations"] = ["Writer advice"]
    task = _tasks.build_leaf_task(run, critic).content.decode()
    assert _OBSERVED in task and "Author preference" not in task and "Writer advice" not in task
    extra["leaf_projections"] = {critic["path"]: "default"}
    with pytest.raises(ValueError):
        _projections.validate_run_projections(run)


def test_council_neutral_cards_require_identical_admitted_digest_for_all_critics(tmp_path):
    run, first = _prompt_run(tmp_path, name="critic-a", role="inspector", workflow="ergora-design-council")
    second = {**first, "path": "root/critic-b", "short_path": "critic-b"}
    run["leaves"].append(second)
    run["node_states"][second["path"]] = {}
    run["admission"]["routes"].append({"path": second["path"], "tool": "claude"})
    run["initial_context"]["recalled_lessons"] = {
        "text": "FACTPRIVATE", "handles": [{"text_span": [0, 4]}, {"backend": "codex", "text_span": [4, 11]}],
    }
    digest = hashlib.sha256((lessons.HEADER + "FACT").encode()).hexdigest()
    common = {item["path"]: digest for item in run["leaves"]}
    run["admission"]["council_round"] = {"workflow": run["workflow"]["id"]}
    run["admission"]["preset_leaf_projections"] = dict.fromkeys(common, _projections.PROJECTION_REVIEWER_FACTUAL)
    run["admission"]["neutral_premise_cards"] = common
    for critic in run["leaves"]:
        task = _tasks.build_leaf_task(run, critic).content.decode()
        assert lessons.HEADER + "FACT" in task and "PRIVATE" not in task and "shared-case://" not in task
    common[second["path"]] = "0" * 64
    with pytest.raises(ValueError, match="common neutral"):
        _tasks.build_leaf_task(run, first)
    run["workflow"]["id"] = "ergora-evidence-report"
    assert "FACT" not in _tasks.build_leaf_task(run, first).content.decode()
