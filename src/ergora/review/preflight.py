"""Offline normalization of operator-supplied review evidence."""

import json
import re
from collections import Counter
from pathlib import Path

from ergora._paths import DATA_ROOT
from ergora.configuration import validation
from ergora.identity import canonical_json_bytes, canonical_sha256, sha256_bytes
from ergora.review import packets
from ergora.storage.assets import parse_json, read_raw, write_atomic_text

_SCHEMA = json.loads((DATA_ROOT / "schemas/review-preflight.json").read_text(encoding="utf-8"))
SUMMARY_BYTES = 16_384
_SURFACES = {
    "authorization": {"auth", "authn", "authz", "authentication", "authorization", "permissions", "acl", "rbac"},
    "sensitive data": {"secret", "secrets", "credentials", "crypto", "tokens", "token", "tls"},
    "execution boundary": {"sandbox", "subprocess", "execution", "mcp", "security", "isolation"},
    "external input": {"api", "http", "webhook", "network", "deserialization"},
}


def security_surface_touched(paths: list[str]) -> list[dict]:
    hits = []
    for path in sorted(set(paths)):
        words = set(re.split(r"[^a-z0-9]+", path.lower()))
        if reasons := [label for label, terms in _SURFACES.items() if words & terms]:
            hits.append({"path": path, "reasons": reasons})
    return hits


def aggregate(plan: dict) -> dict:
    """Summarize the entire committed inventory independently of any packet-bound check report."""
    changes = plan["changes"]
    paths = [row[key] for row in changes for key in ("old_path", "new_path") if row[key]]
    hits = security_surface_touched(paths)
    return {"changed_files": len(changes), "slices": len(plan["slices"]),
            "added": sum(row["added"] or 0 for row in changes), "deleted": sum(row["deleted"] or 0 for row in changes),
            "totals_by_category": plan["totals_by_category"], "coverage": plan["coverage"],
            "security_surfaces": dict(Counter(reason for hit in hits for reason in hit["reasons"])),
            "unresolved_edges": len(plan["unresolved_edges"]), "limitations": len(plan["limitations"])}


def binding(meta: dict, subject: str, scope: str) -> dict:
    head = meta["repository"]["head"]
    if subject not in (head, meta["packet_sha256"]):
        raise ValueError("Review preflight subject differs from packet and candidate")
    return {"packet_sha256": meta["packet_sha256"], "candidate_head": head, "subject_digest": subject,
            "review_scope": scope, "scope_sha256": canonical_sha256({
                "review_scope": scope, "changed_paths": meta["changed_paths"], "context_paths": meta["context_paths"],
            })}


def _check_identity(document: dict, expected: dict) -> None:
    for key, value in expected.items():
        if key in document and document[key] != value:
            raise ValueError(f"Review preflight {key} mismatch")


def _sarif(document: dict, expected: dict) -> list[dict]:
    if document.get("version") != "2.1.0" or not isinstance(document.get("runs"), list):
        raise ValueError("Expected SARIF 2.1.0 with runs")
    rows = []
    for run in document["runs"]:
        driver = run["tool"]["driver"]
        for provenance in run.get("versionControlProvenance", []):
            if provenance.get("revisionId", expected["candidate_head"]) != expected["candidate_head"]:
                raise ValueError("SARIF revision differs from candidate")
        results = run.get("results", [])
        if not isinstance(results, list):
            raise ValueError("Invalid SARIF results")
        if not results:
            rows.append({"check_id": driver["name"], "status": "unknown", "message": "No results supplied"})
        for result in results:
            message = result["message"]
            row = {"tool": driver["name"], "check_id": result.get("ruleId", driver["name"]),
                   "status": "unknown", "level": result.get("level", "warning"),
                   "message": message.get("text", message.get("markdown", message.get("id")))}
            if "version" in driver:
                row["tool_version"] = driver["version"]
            if result.get("locations"):
                location = result["locations"][0].get("physicalLocation", {})
                row["file"] = location.get("artifactLocation", {}).get("uri", "")
                row["line"] = location.get("region", {}).get("startLine", 0)
            rows.append(row)
    return rows


def _checks(document: dict, expected: dict) -> list[dict]:
    rows = document.get("checks", [document])
    if not isinstance(rows, list):
        raise ValueError("Expected an array of check observations")
    fields = _SCHEMA["$defs"]["check"]["properties"]
    normalized = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Expected a check object")
        _check_identity(row, expected)
        normalized.append({key: row[key] for key in fields if key in row})
    return normalized


def _excerpt(row: dict) -> dict:
    """Keep status and a stable identifier even when the check details overflow."""
    detail = dict(row)
    if message := row.get("message"):
        raw = message.encode()
        if len(raw) > 1024:
            detail["message"] = raw[:1024].decode("utf-8", errors="ignore") + "…"
    if len(canonical_json_bytes(detail)) <= 2048:
        return detail
    identity = {key: row[key] for key in ("check_id", "status", "report_sha256") if key in row}
    if len(canonical_json_bytes(identity)) > 2048:
        raw = row["check_id"].encode()
        prefix = raw[:256].decode("utf-8", errors="ignore")
        identity["check_id"] = f"{prefix}… [sha256={sha256_bytes(raw)}]"
    return identity


def summarize(rows: list[dict]) -> dict:
    """Prioritize failures and count every observation, including rows that cannot fit."""
    counts = Counter(row["status"] for row in rows)
    summary = {"items": [], "omitted": len(rows), "status_counts": dict(counts)}
    priority = {"failed": 0, "error": 0, "blocked": 0, "unknown": 1, "skipped": 1, "passed": 2}
    ordered = sorted((_excerpt(row) for row in rows), key=lambda row: (priority[row["status"]], canonical_json_bytes(row)))
    used = 0
    items = []
    for row in ordered:
        size = len(canonical_json_bytes(row)) + bool(items)
        remaining = len(rows) - len(items) - 1
        if used + size + len(canonical_json_bytes({**summary, "omitted": remaining})) <= SUMMARY_BYTES:
            items.append(row)
            used += size
    return {**summary, "items": items, "omitted": len(rows) - len(items)}


def verify(bundle: dict, expected: dict) -> None:
    validation.validate(bundle, _SCHEMA, "Review preflight")
    _check_identity(bundle, expected)
    if bundle["bundle_sha256"] != canonical_sha256({k: v for k, v in bundle.items() if k != "bundle_sha256"}):
        raise ValueError("Review preflight digest mismatch")
    if not bundle["evidence_sha256"] and (not bundle["unavailable"] or bundle["summary"]["items"]):
        raise ValueError("Review preflight missing report digests")
    summary = bundle["summary"]
    counts = Counter(summary["status_counts"])
    if (sum(counts.values()) != len(summary["items"]) + summary["omitted"]
            or Counter(row["status"] for row in summary["items"]) - counts
            or any(row.get("report_sha256") not in bundle["evidence_sha256"] for row in summary["items"])):
        raise ValueError("Review preflight counts or report references differ from evidence")
    if len(canonical_json_bytes(summary)) > SUMMARY_BYTES:
        raise ValueError("Oversized review preflight summary")


def read(path: Path, expected: dict) -> dict:
    bundle = parse_json(read_raw(path, 65_536).decode(), "Review preflight", finite=True, bounded=True)
    verify(bundle, expected)
    return bundle


def _report(raw: bytes, kind: str, expected: dict) -> tuple[str, list[dict]]:
    document = parse_json(raw.decode("utf-8-sig"), "Review report", finite=True, bounded=True)
    if not isinstance(document, dict):
        raise ValueError("Expected a review report object")
    _check_identity(document, expected)
    try:
        rows = (_sarif if kind == "sarif" else _checks)(document, expected)
    except (KeyError, TypeError, IndexError, AttributeError) as error:
        raise ValueError(f"Malformed {kind} report") from error
    for row in rows:
        validation.validate(row, _SCHEMA["$defs"]["check"], "Review check")
    return sha256_bytes(raw), rows


def import_preflight(packet: Path, output: Path, *, sarif: list[Path], checks: list[Path],
                     selection: tuple[str, str] = ("packet", "static-only")) -> dict:
    if output.resolve().is_relative_to(packet.resolve()):
        raise ValueError("Write review preflight outside the packet directory")
    verified = packets.read(packet)
    doc = verified["packet"]
    meta = {"packet_sha256": verified["packet_sha256"], "repository": doc["repository"],
            "changed_paths": [row["path"] for row in doc["changes"]], "context_paths": doc["context_paths"]}
    subject, scope = selection
    expected = binding(meta, {"packet": meta["packet_sha256"], "head": meta["repository"]["head"]}[subject], scope)
    if len(sarif) + len(checks) > 64:
        raise ValueError("Select at most 64 review reports")
    digests, rows, missing = [], [], 0
    remaining = 10_000_000
    for kind, paths in (("sarif", sarif), ("check", checks)):
        for path in paths:
            if not path.exists():
                missing += 1
                continue
            raw = read_raw(path, remaining)
            remaining -= len(raw)
            digest, items = _report(raw, kind, expected)
            digests.append(digest)
            rows.extend({**item, "report_sha256": digest} for item in items)
    bundle = {**expected, "schema_version": 1, "provenance": "operator_attestation", "authority_effect": "none",
              "evidence_sha256": sorted(digests), "unavailable": missing if digests else max(1, missing),
              "summary": summarize(rows)}
    bundle["bundle_sha256"] = canonical_sha256(bundle)
    verify(bundle, expected)
    write_atomic_text(output, canonical_json_bytes(bundle).decode() + "\n", exclusive=True)
    return bundle
