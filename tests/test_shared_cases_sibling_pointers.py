"""Advisory sibling discovery uses published cases, independently of Tier-1 applicability."""

import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from ergora.improvement import memory, shared_cases

_WARNING = "causal_conv1d_fn is falling back"
_OBSERVED = "[rank17 07:57:11] causal_conv1d_fn is falling back..."
_NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(shared_cases, "now", lambda: _NOW.isoformat())
    root = tmp_path / "authorized"
    root.mkdir()
    return root


def _publish(library, name, *, project="VE-AE", revision=1, environment="H100", **updates):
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


def test_vla_exact_warning_recalls_ve_ae_before_hardware_keyword_hits_without_claims(library):
    _publish(library, "a-nearby", aliases=["causal_conv1d_fn"], error_signatures=["causal_conv1d_fn is falling back slowly"])
    original = _publish(library, "ve-ae", environment="A100")
    _publish(library, "same-track", project="VLA")
    pointers = shared_cases.sibling_pointers(library, query_text="Convolution fallback", error_signatures=[_OBSERVED],
                                             hardware="H100", exclude_project="vla")
    assert [row["case_id"] for row in pointers] == ["ve-ae", "a-nearby"]
    first = pointers[0]
    assert first["match"] == "error_signature" and first["sha256"] == original["sha256"]
    assert first["revision"] == 1 and first["uri"] == "shared-case://ve-ae/1"
    rendered = shared_cases.render_sibling_pointers(pointers)
    assert f"[ADVISORY ONLY] shared-case://ve-ae/1 sha256={original['sha256']}" in rendered
    assert "causal_conv1d_fn" in rendered
    assert all("different project/revision" in line and "verify locally" in line for line in rendered.splitlines())
    for forbidden in ("trajectory", "Certified", "3.81", "runs/", "verified", "rank17"):
        assert forbidden not in rendered and forbidden not in json.dumps(pointers)
    assert shared_cases.show(library, "ve-ae", revision=1, sha256=first["sha256"])["record"] == {
        **original, "applicability_match": {"status": "unknown", "missing": ["project", "technology", "environment", "version"],
                                            "mismatched": []}}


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
    scope = {"project": "VE-AE", "repo_identity": "encoder", "commit": "a" * 40,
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
    for change in ({"project": "VLA"}, {"commit": "b" * 40}, {"repo_identity": "other"}):
        target = {**scope, **change}
        assert not memory.lesson_applies(scope, target)
        assert not list(shared_cases.applicable_lesson_cards(library, target, _NOW))
    advisory, = shared_cases.sibling_pointers(library, query_text=_OBSERVED, exclude_project="VLA")
    assert advisory["case_id"] == document["id"]
