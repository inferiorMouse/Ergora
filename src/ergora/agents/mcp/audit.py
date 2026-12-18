"""Authenticate native Task MCP receipts, recording delivered ranges and explicit ingestion contracts."""

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import Any

import ergora.agents.mcp.paging as mcp_paging
import ergora.agents.mcp.resources as mcp_resources
from ergora.agents.repository import git_blobs, git_object_store, repo_views
from ergora.evidence import mcp_cleanup
from ergora.identity import canonical_sha256
from ergora.storage.artifact_query import select_query_target


def read_audit(audit: Path) -> bytes:
    """Read a native MCP audit file once without following symlinks or blocking on FIFOs."""
    import errno

    from ergora.storage.assets import read_regular_bytes

    try:
        return read_regular_bytes(Path(audit), max_bytes=mcp_cleanup.MAX_AUDIT_BYTES, reject_symlink_ancestors=True)
    except (FileNotFoundError, NotADirectoryError) as error:
        raise ValueError("Required native task MCP connection receipt is missing or oversized") from error
    except OSError as error:
        if error.errno == errno.ENXIO:
            raise ValueError("Required native task MCP connection receipt is missing or oversized") from error
        raise


def verify_native(audit: Path, scope_sha256: str, *, expected_tools: list[str] | None = None) -> dict:
    scope = None
    if re.fullmatch(r"[a-f0-9]{32}\.mcp-native\.jsonl", audit.name):
        scope = mcp_cleanup.read_scope(audit.with_name(audit.name.removesuffix(".mcp-native.jsonl") + ".scope.json"), scope_sha256)
        if expected_tools is not None and expected_tools != scope["tools"]:
            raise ValueError("Expected tools differ from the authenticated Task MCP scope")
        expected_tools = scope["tools"]
    raw = read_audit(audit)
    return native_receipt(raw, audit, scope_sha256, expected_tools=expected_tools, scope=scope)


def same_receipt(recorded: object, recomputed: dict, path: Path) -> bool:
    return (isinstance(recorded, dict) and isinstance(recorded.get("receipt"), str)
            and Path(recorded["receipt"]).name == path.name
            and Path(recorded["receipt"]).parent.name == path.parent.name
            and {k: v for k, v in recorded.items() if k != "receipt"}
            == {k: v for k, v in recomputed.items() if k != "receipt"})


def verify_preflight(path: Path, digest: str, scope: dict, recorded: dict) -> dict:
    raw = read_audit(path)
    cleanup = mcp_cleanup.verify_cleanup(raw, digest)
    receipt = native_receipt(raw, path, digest, expected_tools=scope["tools"], scope=scope)
    if recorded.get("cleanup") == cleanup and same_receipt(recorded.get("receipt"), receipt, path):
        return cleanup
    if (scope["schema_version"] == 1 and scope["tools"] == mcp_cleanup.TOOLS and not {"external_artifacts", "repo_view"} & scope.keys()
            and not {"cleanup", "receipt"} & recorded.keys()):
        # Original probes called list successfully before operation receipts were recorded.
        calls = [e for e in mcp_cleanup.parse_audit_events(raw, "Task MCP preflight") if e.get("method") == "tools/call"]
        if calls and all(e.get("tool") == "list" and e.get("success") is True and "operation" not in e for e in calls):
            return cleanup
    raise ValueError("Task MCP preflight audit differs from the recorded receipt")


def native_receipt(raw: bytes, audit: Path, scope_sha256: str, *, expected_tools: list[str] | None = None,
                   scope: dict | None = None) -> dict:
    events = mcp_cleanup.parse_audit_events(raw, "Native task MCP receipt")
    expected = mcp_cleanup.TOOLS if expected_tools is None else expected_tools
    ready = next(
        (
            event
            for event in events
            if event.get("method") == "tools/list" and event.get("success") is True and event.get("tools") == expected
            and expected in mcp_cleanup.SCOPE_SCHEMA["properties"]["tools"]["enum"]
        ),
        None,
    )
    if ready is None or any(event.get("scope_sha256") != scope_sha256 or (
        event.get("method") == "tools/list" and event.get("tools") != expected) or (
        event.get("method") == "tools/call" and event.get("success") is True and event.get("tool") not in expected)
        for event in events):
        raise ValueError("Required native task MCP tools/list did not succeed")
    if scope is not None:
        list(_scoped_reads(scope, events))
    # SDK v2 also accepts protocol-valid stateless requests without initialize.
    # Its successful tools/list response is readiness evidence for both eras.
    return {
        "ready": True,
        **({"audit_capacity_reached": True} if any(e.get("event") == "audit_capacity" for e in events) else {}),
        "handshake_observed": any(
            event.get("method") == "initialize" and event.get("success") is True for event in events
        ),
        "protocol_version": ready.get("protocol_version"),
        "tools": ready["tools"],
        "receipt": str(audit),
        "receipt_sha256": hashlib.sha256(raw).hexdigest(),
    }


def validated_read_range(files: dict, event: dict) -> tuple[str, tuple[int, int]] | None:
    if event.get('method') != 'tools/call' or event.get('success') is not True or event.get('tool') != 'read':
        return None
    read = event.get('read')
    if read is None:  # Earlier audit versions prove readiness only.
        return None
    if not isinstance(read, dict):
        raise ValueError('Native resource read differs from its fixed scope')
    uri = read.get('uri')
    if not isinstance(uri, str) or uri not in files:
        raise ValueError('Native resource read differs from its fixed scope')
    expected = files[uri]
    size, offset, count = read.get('size'), read.get('offset'), read.get('bytes')
    if (read.get('sha256') != expected['sha256'] or type(size) is not int or size != expected['size']
            or type(offset) is not int or type(count) is not int
            or count > git_blobs._PAGE_BYTES or not 0 <= offset <= offset + count <= expected['size']):
        raise ValueError('Native resource read differs from its fixed scope')
    return uri, (offset, offset + count)


def _external_delivery(event: dict, resources: dict, experiments: mcp_resources.ExperimentResources) -> bool:
    receipt = event.get("receipt") or event.get("read") or {}
    if not isinstance(receipt, dict):
        return False
    uri = receipt.get("uri")
    is_external = receipt.get("kind") == "external_artifact" or event.get("tool") == "query"
    if isinstance(uri, str) and (uri == "experiments" or uri.startswith("experiments/")):
        if not is_external or event["tool"] != "read":
            raise ValueError("Expected a scoped experiment slice receipt")
        member = experiments.file(uri)
        artifact = mcp_resources._ExternalArtifact(member)
        handle = artifact.handle
        matched = validated_read_range({uri: {"size": handle["size_bytes"], "sha256": handle["sha256"]}}, event)
        if matched is None or hashlib.sha256(artifact.read(*matched[1])).hexdigest() != receipt["slice_sha256"]:
            raise ValueError("Experiment slice differs from its fixed scope")
        return True
    if not isinstance(uri, str) or uri not in resources:
        if is_external:
            raise ValueError("External artifact receipt differs from its fixed scope")
        return False
    handle = resources[uri]["handle"]
    if not is_external:
        raise ValueError("External artifact read lacks its verified slice receipt")
    if event["tool"] == "query":
        target, selected = select_query_target(handle, receipt["adapter"], receipt["target"])
        expected_index = selected["sha256"] if target == "derived_index" else None
        if receipt["artifact_sha256"] != handle["sha256"] or receipt["derived_index_sha256"] != expected_index:
            raise ValueError("External query receipt differs from its fixed scope")
    else:
        validated_read_range({uri: {"size": handle["size_bytes"], "sha256": handle["sha256"]}}, event)
    return True


def _validate_git_object_repo_read(
    store: git_object_store._GitObjectStore,
    objects: Mapping[str, tuple[str, int]],
    event: dict,
) -> None:
    if event.get("tool") != "read":
        raise ValueError("Native resource read differs from its fixed scope")
    read = event.get("read")
    op = event.get("operation")
    if not isinstance(read, dict) or not isinstance(op, dict):
        raise ValueError("Native resource read differs from its fixed scope")
    uri = read.get("uri")
    if not isinstance(uri, str) or not uri.startswith("repo/"):
        raise ValueError("Native resource read differs from its fixed scope")
    rel = uri.removeprefix("repo/")
    pinned = objects.get(rel)
    if pinned is None:
        raise ValueError("Native resource read differs from its fixed scope")
    oid, expected_size = pinned
    size, offset, count = read.get("size"), read.get("offset"), read.get("bytes")
    if (type(size) is not int or size != expected_size
            or type(offset) is not int or type(count) is not int
            or count > git_blobs._PAGE_BYTES or not 0 <= offset <= offset + count <= expected_size
            or op.get("uri") != uri or op.get("offset") != offset
            or event.get("receipt_sha256") != canonical_sha256(read)):
        raise ValueError("Native resource read differs from its fixed scope")
    data, expected_sha256 = store.read_blob_digest(oid, expected_size)
    expected_slice = hashlib.sha256(data[offset:offset + count]).hexdigest()
    if read.get("sha256") != expected_sha256 or read.get("slice_sha256") != expected_slice:
        raise ValueError("Native resource read differs from its fixed scope")


class _GitAuditVerifier:
    def __init__(self, repo: dict):
        self.repo = repo
        self._store: git_object_store._GitObjectStore | None = None
        self._objects: Mapping[str, tuple[str, int]] | None = None

    def validate(self, event: dict) -> None:
        if self._objects is None:
            if self._store is None:
                self._store = git_object_store._GitObjectStore(Path(self.repo["git_dir"]))
            self._objects = repo_views.verified_git_index(self.repo, self._store)
        if self._store is None:
            raise RuntimeError("Git audit store is not initialized")
        if event["tool"] == "outline":
            if event["operation"]["uri"].removeprefix("repo/") not in self._objects:
                raise ValueError("Outline differs from its fixed scope")
            return
        _validate_git_object_repo_read(self._store, self._objects, event)

    def close(self) -> None:
        if self._store is not None:
            self._store.close()


def _verified_repo_operation(event: dict, verifier: _GitAuditVerifier | None, repo_files: dict,
                             snapshots: dict[str, mcp_resources._SnapshotResource], repo: dict) -> bool:
    outline = event.get("tool") == "outline"
    read = event.get("read")
    if not outline and not (isinstance(read, dict) and read.get("kind") == "repo_file"):
        return False
    if verifier is not None:
        verifier.validate(event)
    elif outline:
        if event["operation"]["uri"] not in repo_files:
            raise ValueError("Outline differs from its fixed scope")
    else:
        _verify_snapshot_read(event, repo_files, snapshots, repo)
    return True


def _verified_packet_read(event: dict, files: dict, snapshots: dict) -> bool:
    read = event.get("read")
    if not isinstance(read, dict) or read.get("kind") != "packet_file":
        return False
    _verify_snapshot_read(event, files, snapshots)
    return True


def _verify_snapshot_read(event: dict, files: dict, snapshots: dict, repo: dict | None = None) -> None:
    label = "Repository" if repo else "Packet"
    delivered = validated_read_range(files, event)
    if delivered is None:
        raise ValueError(f"Missing {label.lower()} read receipt")
    uri, (start, end) = delivered
    entry = files[uri]
    if uri not in snapshots:
        root, name = (repo["root"], uri.removeprefix("repo/")) if repo else (entry["root"], entry["git_object"])
        snapshots[uri] = mcp_resources._SnapshotResource(Path(root), name, entry["size"], entry["sha256"], sealed=True)
    op = event.get("operation", {})
    if (op.get("offset") != start or op.get("uri") != uri
            or hashlib.sha256(snapshots[uri].read(start, end)).hexdigest() != event["read"].get("slice_sha256")):
        raise ValueError(f"{label} slice differs from its fixed scope")


def _scoped_read_events(scope: dict, events: list[dict]):
    """Authenticate each successful read against its original grant and operation."""
    repo = scope.get("repo_view", {})
    snapshots: dict[str, mcp_resources._SnapshotResource] = {}
    experiments = mcp_resources.ExperimentResources(scope)
    git_verifier = _GitAuditVerifier(repo) if repo.get("mode") == "git-objects" else None
    repo_files = {} if git_verifier is not None else {"repo/" + name: row for name, row in repo.get("files", {}).items()}
    try:
        for event in events:
            if event.get("method") != "tools/call":
                continue
            if repo or scope.get("external_artifacts") or scope.get("packet_files") or "operation" in event or event.get("tool") == "outline":
                op = event.get("operation") or {}
                if (op.get("attempt") != scope.get("run_id") or op.get("commit") != repo.get("commit")
                        or (event.get("success") and event["tool"] not in scope["tools"])):
                    raise ValueError("Operation audit differs from its fixed scope")
            if event.get("success") is not True:
                continue
            if event["tool"] == "outline":
                uri = event["operation"]["uri"]
                if uri.startswith(("packet/", "context/")):
                    grants = scope.get("packet_files" if uri.startswith("packet/") else "external_artifacts", {})
                    if uri not in grants:
                        raise ValueError("Outline differs from its fixed scope")
                    continue
            if _external_delivery(event, scope.get("external_artifacts", {}), experiments):
                if event["tool"] == "read":
                    yield event
                continue
            if (_verified_packet_read(event, scope.get("packet_files", {}), snapshots)
                    or _verified_repo_operation(event, git_verifier, repo_files, snapshots, repo)):
                if event["tool"] == "read":
                    yield event
                continue
            if validated_read_range(scope["files"], event) is not None:
                yield event
    finally:
        if git_verifier is not None:
            git_verifier.close()


def _span(read: dict) -> tuple[int, int]:
    return read["offset"], read["offset"] + read["bytes"]


def _scoped_reads(scope: dict, events: list[dict]):
    for event in _scoped_read_events(scope, events):
        read = event["read"]
        # Repository and packet reads need delivery proof but never count as attachment spans.
        span = None if read.get("kind") in ("repo_file", "packet_file") else _span(read)
        yield read["uri"], span, (event.get("operation") or {}).get("output_sha256"), read["bytes"]


INCOMPLETE_EVIDENCE_DELIVERY = "incomplete_evidence_delivery"


class IncompleteResourceCoverageError(ValueError):
    """Confirmed incomplete delivery of one or more mandatory scoped resources on an intact audit."""

    def __init__(self, gaps: list[tuple[str, int, list[tuple[int, int]]]]) -> None:
        self.missing = [self._row(uri, size, _covered(spans)) for uri, size, spans in gaps]
        self._gaps = gaps
        super().__init__(self._message(self.missing[0]))

    @staticmethod
    def _row(uri: str, size: int, covered: int) -> dict[str, Any]:
        return {"uri": uri, "size": size, "covered_bytes": covered, "missing_bytes": size - covered}

    @staticmethod
    def _message(first: dict) -> str:
        return f"Required scoped resource was not completely read: {first['uri']} (missing {first['missing_bytes']} bytes)"

    def diagnostic(self) -> dict[str, Any]:
        return {"missing_resources": list(self.missing)}

    def verified_failure(self, diagnostic: dict | None) -> dict:
        """Authenticate the whole recorded diagnostic, including old receipts that measured the initial prefix."""
        missing = self.missing
        if canonical_sha256(diagnostic) != canonical_sha256(self.diagnostic()):
            missing = [self._row(uri, size, spans[0][1] if spans and spans[0][0] == 0 else 0)
                       for uri, size, spans in self._gaps]
            if canonical_sha256(diagnostic) != canonical_sha256({"missing_resources": missing}):
                raise ValueError("Host-validation failure differs from original result or audit")
        return {"missing_resources": missing, "error": self._message(missing[0])}


def _covered(spans: list[tuple[int, int]]) -> int:
    return sum(end - start for start, end in spans)


def require_external_read(record: dict | None, artifact: dict, subject: str) -> None:
    """Match any observed ranges to the sealed workspace. Ingestion is enforced in verify_reads."""
    size, uri = artifact["size"], artifact["uri"]
    if (type(size) is not int or size <= 0 or (record is not None and
            (record.get("size") != size or record.get("sha256") != artifact["sha256"]))):
        raise ValueError(f"Workspace read receipt differs from sealed artifact {uri}")
    if record is not None and any(type(start) is not int or type(end) is not int or not 0 <= start <= end <= size
                                  for start, end in record["intervals"]):
        raise ValueError(f"{subject} with a read outside sealed artifact {uri}")


_Delivery = frozenset[str] | None | Callable[[], frozenset[str] | None]


def _collect_verified_spans(
    reads,
    required_uris: Collection[str],
    optional_uris: Collection[str],
    delivered_output_digests: _Delivery,
    strict_delivery: bool,
    observed_uris: set[str] | None = None,
) -> tuple[dict[str, list[tuple[int, int]]], dict[str, list[tuple[int, int]]]]:
    ranges: dict[str, list[tuple[int, int]]] = {uri: [] for uri in required_uris}
    optional_ranges: dict[str, list[tuple[int, int]]] = {}
    # Always exhaust the scoped audit. Interrupted turns may stop between the server
    # response and native delivery, so only open their transcript for optional reads.
    missing_repo = False
    missing_optional = False
    for uri, span, output_digest, count in reads:
        if not strict_delivery and uri not in optional_uris:
            continue
        if callable(delivered_output_digests):
            delivered_output_digests = delivered_output_digests()
        if delivered_output_digests is not None and output_digest not in delivered_output_digests:
            missing_repo |= span is None
            missing_optional |= span is not None and uri in optional_uris
            continue
        if observed_uris is not None and count > 0:
            observed_uris.add(uri)
        if span is None:
            continue
        if uri in ranges:
            ranges[uri].append(span)
        elif uri in optional_uris and span[1] > span[0]:
            optional_ranges.setdefault(uri, []).append(span)
    if strict_delivery and missing_repo:
        raise ValueError("Repository read lacks intact native delivery")
    if strict_delivery and missing_optional:
        raise ValueError("Optional reference read lacks intact native delivery")
    return ranges, optional_ranges


def _scope_events(scope: dict, audit: bytes) -> list[dict]:
    events = mcp_cleanup.parse_audit_events(audit, "Native resource read audit")
    if "run_id" in scope:
        digest = hashlib.sha256(json.dumps(scope, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        if any(event.get("scope_sha256") != digest for event in events):
            raise ValueError("Read receipt belongs to a different task scope")
    return events


def _read_meter(ranges):
    spans = mcp_paging.merge_byte_spans([(start, end) for start, end in ranges if end > start])
    total = _covered(ranges)
    return spans, total, total - _covered(spans)


def tool_bytes(audit: bytes) -> dict[str, int]:
    """Meter a previously authenticated audit, including query output in the total only."""
    ranges: dict[str, list[tuple[int, int]]] = {}
    total = repeated = 0
    for event in mcp_cleanup.parse_audit_events(audit, "Tool metering"):
        if event.get("method") != "tools/call" or event.get("success") is not True:
            continue
        if event.get("tool") == "read" and (read := event.get("read")):
            ranges.setdefault(read["uri"], []).append(_span(read))
        elif event.get("tool") == "query" and (query := event.get("receipt")):
            total += query["output_bytes"]
    for reads in ranges.values():
        _, size, overlap = _read_meter(reads)
        total += size
        repeated += overlap
    return {"tool_output_bytes": total, "repeated_read_bytes": repeated}


def _delivery_basis(issued, matched):
    if matched is None:
        return "server_audit_only"
    return "native_output_matched" if matched == issued else "uncorroborated_server_reads"


def _resource_coverage(item, reads, matched):
    issued, total, repeated = _read_meter(reads)
    spans = issued if matched is None else _read_meter(matched)[0]
    unmatched = [] if matched is None else mcp_paging.uncovered_spans(issued, spans)
    gaps = mcp_paging.uncovered_spans([(0, item["size"])], spans)
    unread = mcp_paging.bounded_unread([[a, b] for a, b in gaps])
    server_bytes = total - repeated
    native_bytes = None if matched is None else _covered(spans)
    return {**item, "read_calls": len(reads), "server_issued_covered_bytes": server_bytes,
            "native_matched_covered_bytes": native_bytes, "delivery_basis": _delivery_basis(server_bytes, native_bytes),
            "spans": [[a, b] for a, b in spans], "uncorroborated_server_spans": [[a, b] for a, b in unmatched],
            "unread_spans": unread, "unread_tail_coalesced": len(unread) < len(gaps),
            "missing_bytes": item["size"] - _covered(spans), "repeated_read_bytes": repeated}


def summarize_read_coverage(scope: dict, audit: bytes, *, delivered_output_digests: frozenset[str] | None = None) -> dict:
    """Observe authenticated reads and explicit ingestion targets without enforcing delivery."""
    events = _scope_events(scope, audit)
    counts = Counter()
    for event in events:
        if event.get("method") == "tools/call" and event.get("success") is True:
            tool = event.get("tool")
            if not isinstance(tool, str) or ("tools" in scope and tool not in scope["tools"]):
                raise ValueError("Tool audit differs from its fixed scope")
            if tool != "read":
                counts[tool] += 1
    items, issued, matched = {}, {}, {}
    for uri in mcp_resources.exhaustive_uris(scope):
        if uri in scope["files"]:
            handle = scope["files"][uri]
            items[uri] = {"kind": "attachment", "size": handle["size"], "sha256": handle["sha256"]}
        else:
            handle = scope["external_artifacts"][uri]["handle"]
            items[uri] = {"kind": "external_artifact", "size": handle["size_bytes"], "sha256": handle["sha256"]}
    for event in _scoped_read_events(scope, events):
        counts["read"] += 1
        read = event["read"]
        uri = read["uri"]
        kind = "attachment" if uri in scope["files"] else read["kind"]
        items[uri] = {"kind": kind, "size": read["size"], "sha256": read["sha256"]}
        issued.setdefault(uri, []).append(_span(read))
        digest = (event.get("operation") or {}).get("output_sha256")
        if delivered_output_digests is not None and digest in delivered_output_digests:
            matched.setdefault(uri, []).append(_span(read))
    rows = {uri: _resource_coverage(items[uri], issued.get(uri, []),
                                   None if delivered_output_digests is None else matched.get(uri, []))
            for uri in sorted(items)}
    totals = {k: sum(row[k] for row in rows.values())
              for k in ("server_issued_covered_bytes", "missing_bytes", "repeated_read_bytes")}
    native = None if delivered_output_digests is None else sum(row["native_matched_covered_bytes"] for row in rows.values())
    return {"resources": rows, "resource_count": len(rows), "tool_counts": dict(counts),
            "audit_capacity_reached": any(e.get("event") == "audit_capacity" for e in events),
            "native_matched_covered_bytes": native, "delivery_basis": _delivery_basis(totals["server_issued_covered_bytes"], native),
            **totals}


def _verified_reads(scope: dict, audit: bytes, delivered_output_digests: _Delivery, strict_delivery: bool = True,
                    *, observed_uris: set[str] | None = None) -> tuple[dict, dict, dict]:
    required: dict[str, dict[str, Any]] = {}
    optional_refs: dict[str, dict[str, Any]] = {}
    exhaustive = mcp_resources.exhaustive_uris(scope)
    for uri, details in scope['files'].items():
        if uri in exhaustive:
            required[uri] = details
        elif mcp_resources.is_optional_reference(uri, details):
            optional_refs[uri] = details
        elif not mcp_resources.is_inlined_in_prompt(uri, details):
            required[uri] = details
    for uri in exhaustive - scope["files"].keys():
        handle = scope["external_artifacts"][uri]["handle"]
        required[uri] = {"size": handle["size_bytes"], "sha256": handle["sha256"]}
    events = _scope_events(scope, audit)
    ranges, optional_ranges = _collect_verified_spans(
        _scoped_reads(scope, events), required, optional_refs, delivered_output_digests, strict_delivery, observed_uris,
    )
    optional_read = {
        uri: {
            'sha256': optional_refs[uri]['sha256'],
            'size': int(optional_refs[uri]['size']),
            'read_bytes': _covered(mcp_paging.merge_byte_spans(intervals)),
        }
        for uri, intervals in sorted(optional_ranges.items())
    }
    return required, ranges, optional_read


def optional_reads(scope: dict, audit: bytes, delivered_output_digests: _Delivery, *, strict_delivery: bool = True) -> dict:
    """Authenticate delivered spans without claiming complete mandatory coverage."""
    return _verified_reads(scope, audit, delivered_output_digests, strict_delivery)[2]


def verify_reads(scope: dict, audit: bytes, *, delivered_output_digests: frozenset[str] | None = None,
                 observed_uris: set[str] | None = None) -> dict:
    """Measure delivered bytes, requiring completeness only for explicit ingestion contracts.

    The original invocation owns the scope/audit identities. When native delivery
    digests are supplied, only server read responses matched to intact native
    tool outputs earn coverage credit.
    Inline instructions, context and SKILL.md are already in the sealed prompt.
    """
    required, ranges, optional_read = _verified_reads(scope, audit, delivered_output_digests, observed_uris=observed_uris)
    coverage = {}
    gaps = []
    exhaustive = mcp_resources.exhaustive_uris(scope)
    for uri in sorted(ranges):
        spans = mcp_paging.merge_byte_spans(ranges[uri])
        req_size = int(required[uri]['size'])
        if uri in exhaustive and (not spans or spans != [(0, req_size)]):
            gaps.append((uri, req_size, spans))
        elif spans:
            coverage[uri] = {'sha256': required[uri]['sha256'], 'size': req_size,
                             'covered_bytes': _covered(spans)}
    if gaps:
        raise IncompleteResourceCoverageError(gaps)
    basis = ('Observed byte spans from intact native read responses matched to server receipts'
             if delivered_output_digests is not None else 'Observed byte spans from successful server reads')
    return {
        'schema_version': 1, 'kind': 'observed-resource-coverage', 'attachments': coverage, 'basis': basis,
        **({'optional_references_read': optional_read} if optional_read else {}),
    }
