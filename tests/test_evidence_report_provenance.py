"""Resolving citations is independent of the evidence-report-v1 acceptance contract."""

from copy import deepcopy

import pytest
from fixtures.autopilot_support import report_document

from ergora.definitions import evidence_report, workflows


def test_unsupported_rank_claim_is_structurally_valid_and_unverified():
    payload = {"markdown": "All 32 ranks passed.", "html": "", "sources": [], "limitations": []}
    document = report_document(**payload)
    assert evidence_report.validate_evidence_report_document(document) == payload
    for report in (document, payload):
        assert evidence_report.assess_report_sources(report, frozen_sources=[]) == {
            "resolved_sources": [], "unresolved_sources": [], "evidentiary_status": "unverified",
        }


def test_supplied_uri_path_and_record_id_resolve_against_frozen_run_inputs():
    log = workflows.OperatorEvidence("rank.log", b"rank 0 passed").entry(1)
    frozen = [log, {"path": "src/train.py", "file_sha256": "b" * 64}, {"id": "job-17"}]
    supplied = [
        {"id": "A", "reference": log["uri"], "identity": "sha256:" + log["sha256"], "coverage": "rank 0"},
        {"id": "B", "reference": "src/train.py", "identity": "b" * 64, "coverage": "lines 5-7"},
        {"id": "job-17", "reference": "Job receipt", "identity": "not supplied", "coverage": "status"},
    ]
    document = report_document(sources=supplied)
    original = deepcopy((document, frozen))
    result = evidence_report.assess_report_sources(document, frozen_sources=iter(frozen))
    assert result == {"resolved_sources": supplied, "unresolved_sources": [], "evidentiary_status": "verified_refs"}
    assert (document, frozen) == original
    assert evidence_report.validate_evidence_report_document(document)["sources"] == supplied


def test_one_valid_and_one_stale_reference_leave_report_unverified():
    valid = {"id": "A", "reference": "run/log", "identity": "a" * 64, "coverage": "tail"}
    stale = {"id": "B", "reference": "run/config", "identity": "b" * 64, "coverage": "settings"}
    frozen = {"run/log": "a" * 64, "run/config": "c" * 64}
    document = report_document(sources=[valid, stale])
    for report in (document, evidence_report.validate_evidence_report_document(document)):
        result = evidence_report.assess_report_sources(report, frozen_sources=frozen)
        assert result["evidentiary_status"] == "unverified"
        assert result["resolved_sources"] == [valid]
        assert result["unresolved_sources"] == [stale]


def test_mismatched_digest_missing_reference_and_cross_source_substitution_are_visible():
    permitted = {"id": "A", "reference": "run/log", "identity": "a" * 64, "coverage": "tail"}
    contradicted = {**permitted, "identity": "b" * 64}
    missing = {**permitted, "reference": "other/log"}
    unknown = {**permitted, "reference": "run/unpinned"}
    frozen = {"run/log": "a" * 64, "run/control": "b" * 64, "run/unpinned": {}}
    unresolved = [contradicted, missing, unknown]
    for good in ([], [permitted]):
        report = evidence_report.validate_evidence_report_document(report_document(sources=[*good, *unresolved]))
        result = evidence_report.assess_report_sources(report, frozen_sources=frozen)
        assert result == {"resolved_sources": good, "unresolved_sources": unresolved, "evidentiary_status": "unverified"}
    result = evidence_report.assess_report_sources({"sources": [missing]}, frozen_sources=[permitted])
    assert result["evidentiary_status"] == "unverified"


@pytest.mark.parametrize("field", ["id", "uri", "path", "sha256"])
def test_every_supplied_locator_and_digest_must_belong_to_one_record(field):
    source = {"id": "log", "uri": "evidence/log", "path": "rank.log", "sha256": "a" * 64}
    other = {"id": "config", "uri": "evidence/config", "path": "config.json", "sha256": "b" * 64}
    mixed = {**source, field: other[field]}
    result = evidence_report.assess_report_sources({"sources": [source, mixed]}, frozen_sources=[source, other])
    assert result == {"resolved_sources": [source], "unresolved_sources": [mixed], "evidentiary_status": "unverified"}


def test_ambiguous_source_alias_needs_a_matching_revision():
    versions = [{"path": "run/log", "sha256": value * 64} for value in ("a", "b")]
    ambiguous = {"id": "A", "reference": "run/log", "identity": "not supplied", "coverage": "tail"}
    pinned = {**ambiguous, "identity": versions[0]["sha256"]}
    document = report_document(sources=[ambiguous, pinned])
    result = evidence_report.assess_report_sources(document, frozen_sources=versions)
    assert result == {"resolved_sources": [pinned], "unresolved_sources": [ambiguous], "evidentiary_status": "unverified"}


def test_shared_digest_does_not_disambiguate_distinct_frozen_inputs():
    frozen = [{"id": name, "path": "run/log", "sha256": "a" * 64} for name in ("first", "second")]
    source = {"id": "A", "reference": "run/log", "identity": "a" * 64, "coverage": "tail"}
    result = evidence_report.assess_report_sources(report_document(sources=[source]), frozen_sources=frozen)
    assert result == {"resolved_sources": [], "unresolved_sources": [source], "evidentiary_status": "unverified"}


def test_generic_reference_can_name_an_id_or_uri_but_explicit_paths_cannot_name_ids():
    frozen = [{"uri": "shared", "id": "log", "sha256": "a" * 64},
              {"uri": "other", "id": "shared", "sha256": "b" * 64}]
    ambiguous = {"reference": "shared", "id": "A", "identity": "not supplied", "coverage": "full"}
    pinned = {**ambiguous, "identity": "b" * 64}
    document = report_document(sources=[ambiguous, pinned])
    result = evidence_report.assess_report_sources(document, frozen_sources=frozen)
    assert result["resolved_sources"] == [pinned] and result["unresolved_sources"] == [ambiguous]
    explicit = [{"uri": "log"}, {"path": "log"}, {"uri": "shared", "sha256": "b" * 64}]
    result = evidence_report.assess_report_sources({"sources": explicit}, frozen_sources=frozen)
    assert result["unresolved_sources"] == explicit
