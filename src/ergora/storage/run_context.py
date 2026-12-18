"""Canonical references for frozen Autopilot inputs, shared by persistence and workload identity."""

from collections.abc import Callable
from typing import NamedTuple

from ergora.identity import canonical_json_bytes, canonical_sha256, sha256


def compact_evidence(run: dict) -> dict:
    context = run.get("initial_context", {})
    if "evidence_blob_sha256" not in context:
        return run
    digest = context["evidence_blob_sha256"]
    if not sha256(digest):
        raise ValueError("Frozen operator evidence is missing or invalid")
    if "evidence_files" not in context:
        return run
    if canonical_sha256(context["evidence_files"]) != digest:
        raise ValueError("Frozen operator evidence differs from the admitted snapshot")
    return {**run, "initial_context": {k: v for k, v in context.items() if k != "evidence_files"}}


class ReviewBlob(NamedTuple):
    storage: str
    prefix: str
    field: str
    label: str
    field_type: type = str

    def reference(self, digest: str) -> dict:
        if not sha256(digest):
            raise ValueError(f"Invalid {self.label} digest")
        return {
            "schema_version": 1, "storage": self.storage, "blob_sha256": digest,
            "blob_relpath": f"review-rounds/{self.prefix}-{digest}.json",
        }

    def checked_reference(self, entry: dict) -> dict:
        if not isinstance(entry, dict) or entry.get("storage") != self.storage:
            raise ValueError(f"Invalid {self.label} discriminator")
        expected = self.reference(entry.get("blob_sha256", ""))
        if canonical_json_bytes(expected) != canonical_json_bytes(entry):
            raise ValueError(f"Invalid {self.label} reference")
        return expected

    def check(self, entry: dict) -> None:
        if not isinstance(entry, dict) or "storage" in entry or not isinstance(entry.get(self.field), self.field_type):
            raise ValueError(f"Invalid {self.label} payload")

    def compact(self, entry: dict, store: Callable[["ReviewBlob", dict], dict] | None = None) -> dict:
        """A round hashes its ordered reviewer references. Only the host writer publishes blobs."""
        if store is None and isinstance(entry, dict) and "storage" in entry:
            return self.checked_reference(entry)
        self.check(entry)
        if self is ROUND:
            entry = {**entry, "reviews": [REVIEW.compact(row, store) for row in entry["reviews"]]}
        return self.reference(canonical_sha256(entry)) if store is None else store(self, entry)


ROUND = ReviewBlob("review_round_blob", "round", "reviews", "Autopilot review round blob", list)
REVIEW = ReviewBlob("review_entry_blob", "review", "reviewer_instance", "Autopilot review entry blob")
ADJUDICATION = ReviewBlob("review_adjudication_blob", "adj", "finding_id", "Autopilot review adjudication blob")
