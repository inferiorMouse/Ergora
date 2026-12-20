"""Offline archive evidence delivered to workspace reviewers."""

import hashlib
import json
import os

import pytest

from ergora.interfaces.cli import main
from ergora.operations import evidence


def test_aggregate_rank_telemetry_and_logs_is_compact_and_deterministic(tmp_path):
    archive, out = tmp_path / "archive", tmp_path / "out"
    archive.mkdir()
    for rank in range(500):
        (archive / f"rank{rank}.csv").write_text(f"rank,step_ms\n{rank},{rank}\n")
    (archive / "more.jsonl").write_text('{"count":7,"flag":true,"tied":1}\n{"count":9,"rank":8,"tied":1}\n')
    (archive / "rank0.log").write_text("ready\n" * 20000 + "rank zero done\n")
    (archive / "rank47.log").write_text("RuntimeError: CUDA out of memory rank 47\n" + "padding\n" * 4000)
    (archive / "rank82.txt").write_text("RuntimeError: CUDA out of memory rank 82\n")
    (archive / "timing.tsv").write_text("elapsed\tname\n5.5\trun\n")
    if os.name == "posix":
        (tmp_path / "excluded.csv").write_text("step_ms\n99999\n")
        (archive / "escape.csv").symlink_to(tmp_path / "excluded.csv")
        (archive / "loop").symlink_to(archive)
        os.mkfifo(archive / "pipe.csv")
    args = ["ops", "aggregate-evidence", "--archive-dir", str(archive), "--out-dir", str(out)]
    assert main(args) == 0
    bundle = {p.name: p.read_bytes() for p in out.iterdir()}
    assert len(bundle) == 3 and sum(map(len, bundle.values())) <= 65536
    metrics = json.loads(bundle["telemetry_summary.json"])["metrics"]
    steps = metrics["step_ms"]
    assert [steps[k] for k in ("count", "min", "p50", "p95", "p99", "max")] == pytest.approx(
        [500, 0, 249.5, 474.05, 494.01, 499])
    assert [r["rank"] for r in steps["top_k"]["highest"]] == [499, 498, 497, 496, 495]
    assert steps["top_k"]["lowest"][0]["source"] == "rank0.csv"
    assert metrics["elapsed"]["min"] == 5.5 and metrics["count"]["p50"] == 8 and "flag" not in metrics
    assert [r["rank"] for r in metrics["tied"]["top_k"]["highest"]] == [None, 8]
    logs = bundle["logs_summary.md"]
    assert len(logs) <= 16384 and b"rank zero done" in logs and b"rank47.log" in logs and b"CUDA out of memory" in logs
    assert "2 × runtimeerror" in logs.decode()
    manifest = json.loads(bundle["archive_manifest.json"])
    assert manifest["total_raw_files"] == 505 and manifest["archive_path"] == str(archive)
    assert manifest["total_raw_bytes"] == sum(p.stat().st_size for p in archive.iterdir() if not p.is_symlink() and p.is_file())
    for item in manifest["top_artifacts"]:
        assert hashlib.sha256((archive / item["path"]).read_bytes()).hexdigest() == item["sha256"]
    assert main(args) == 0 and {p.name: p.read_bytes() for p in out.iterdir()} == bundle


def test_publish_and_refresh_alongside_round_evidence(tmp_path):
    archive, out = tmp_path / "raw", tmp_path / "round"
    archive.mkdir()
    out.mkdir()
    receipt = out / "receipt.json"
    receipt.write_bytes(b"original")
    for value in (1, 2):
        (archive / "steps.csv").write_text(f"ms\n{value}\n")
        result = evidence.aggregate_evidence(archive, out)
        assert receipt.read_bytes() == b"original" and receipt.name not in result["files"]
        assert json.loads((out / "telemetry_summary.json").read_bytes())["metrics"]["ms"]["max"] == value


@pytest.mark.parametrize("name", ["nested", "logs_summary.md"])
def test_unsafe_round_entry_named_before_publication(tmp_path, name):
    archive, out = tmp_path / "raw", tmp_path / "round"
    archive.mkdir()
    out.mkdir()
    if name == "nested":
        (out / name).mkdir()
    elif os.name == "posix":
        (out / name).symlink_to(archive / "escape")
    else:
        pytest.skip("Symlink creation requires privileges on Windows")
    with pytest.raises(ValueError, match=name):
        evidence.aggregate_evidence(archive, out)
    assert not (out / "telemetry_summary.json").exists()
    assert not (archive / "escape").exists()


def test_archive_rejects_overlap_unsafe_destination_and_bounds_metric_output(tmp_path):
    archive, out = tmp_path / "raw", tmp_path / "out"
    archive.mkdir()
    (archive / "wide.jsonl").write_text(json.dumps(dict.fromkeys(map(str, range(500)), 1)) + "\n")
    with pytest.raises(ValueError, match="disjoint"):
        evidence.aggregate_evidence(archive, archive / "nested")
    assert not (archive / "nested").exists()
    assert evidence.aggregate_evidence(archive, out)["bytes"] <= 65536
    assert json.loads((out / "telemetry_summary.json").read_bytes())["omitted_metrics"] > 0
    if os.name == "posix":
        link = tmp_path / "link"
        link.symlink_to(archive)
        for source, dest in [(link, out), (archive, link)]:
            with pytest.raises((ValueError, OSError)):
                evidence.aggregate_evidence(source, dest)


def test_nccl_info_does_not_mask_first_failing_rank(tmp_path):
    archive, out = tmp_path / "logs", tmp_path / "summary"
    archive.mkdir()
    (archive / "rank0.log").write_text("NCCL INFO Bootstrap : Using network\n")
    (archive / "rank7.log").write_text("CUDA out of memory\n")
    evidence.aggregate_evidence(archive, out)
    assert json.loads((out / "telemetry_summary.json").read_bytes())["first_failing_rank"] == 7
    assert "First failure in scan order · rank7.log" in (out / "logs_summary.md").read_text(encoding="utf-8")


def test_summary_envelope_respects_budget_with_wide_rank():
    import sqlite3

    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE samples(metric TEXT, value REAL, source TEXT, worker TEXT)")
    db.execute("INSERT INTO samples VALUES ('x', 1.0, 'wide.jsonl', '')")
    overhead = len(evidence._json({"x": evidence._metric(db, "x", 1, 100)}).encode())
    db.execute("UPDATE samples SET metric = ?", ("k" * (40832 - overhead + 1),))
    out = evidence._summary(db, 100, int("9" * 200))
    assert len(out.encode("utf-8")) <= 40960
    assert json.loads(out)["omitted_metrics"] == 1


def test_aggregate_evidence_handles_headerless_csv_and_ignores_info_xtrace(tmp_path):
    archive, out = tmp_path / "raw", tmp_path / "agg"
    archive.mkdir()
    (archive / "physical0.csv").write_text("2026-12-15, 0, 127794, 100.0\n2026-12-15, 0, 128000, 99.5\n", encoding="utf-8")
    (archive / "rank0.log").write_text("+ echo '[INFO] NCCL diagnostics: dump_on_timeout=1'\n[INFO] NCCL healthy\n", encoding="utf-8")
    (archive / "rank3.log").write_text("RuntimeError: CUDA out of memory\n", encoding="utf-8")
    evidence.aggregate_evidence(archive, out)
    summary = json.loads((out / "telemetry_summary.json").read_bytes())
    assert " 0" not in summary["metrics"] and "0" not in summary["metrics"]
    assert summary["metrics"]["col_2"]["max"] == 128000.0
    assert summary["first_failing_rank"] == 3
    assert "First failure in scan order · rank3.log" in (out / "logs_summary.md").read_text(encoding="utf-8")
