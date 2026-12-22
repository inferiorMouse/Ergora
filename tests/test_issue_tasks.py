"""Frozen issue identity validation keeps strict types and complete saved bytes."""

import json
from copy import deepcopy

import pytest
from fixtures.issues_support import bind, native

import ergora.issues.backends as issue_backends
from ergora.identity import canonical_sha256
from ergora.issues import identity as issue_sources


def _make_snapshot(source) -> dict:
    binding = bind(source, "github")
    source.raw = json.dumps(native("github")).encode()
    observed = issue_backends.for_binding(binding).read("7")
    observation = {
        **observed,
        "project": {"id": "demo", "revision": 2},
        "configuration_sha256": "a" * 64,
    }
    payload = {"schema_version": 1, "observation": observation, "tracker_binding": binding}
    return {
        "schema_version": 1,
        "sha256": canonical_sha256(payload),
        "first_observed_at": "2026-11-11T01:02:03Z",
        "payload": payload,
    }


def test_snapshot_validation_keeps_strict_types_and_all_saved_bytes(source):
    saved = _make_snapshot(source)
    issue_sources.validate_snapshot(saved)
    for change in ("boolean-revision", "boolean-native", "huge-native", "body", "etag", "extra"):
        corrupted = deepcopy(saved)
        observed = corrupted["payload"]["observation"]
        if change == "boolean-revision":
            observed["project"]["revision"] = True
        elif change == "boolean-native":
            observed["issue"]["native_id"] = True
        elif change == "huge-native":
            observed["issue"]["native_id"] = 10 ** 1000
        elif change == "body":
            observed["issue"]["body"] += "Changed"
        elif change == "etag":
            observed["response"]["etag"] = False
        else:
            observed["issue"]["extra"] = "unexpected"
        with pytest.raises(ValueError, match="snapshot"):
            issue_sources.validate_snapshot(corrupted)
