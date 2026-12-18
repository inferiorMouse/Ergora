"""Offline cross-slice audit material. Result coverage has no approval authority."""

import tempfile
from pathlib import Path

from ergora.configuration.validation import validate
from ergora.identity import canonical_json_bytes, canonical_sha256, nonblank_text, sha256, sha256_bytes
from ergora.review import findings, ledger, packets, partitions
from ergora.storage.assets import parse_json, publish_directory, read_regular_bytes


def _index(rows: dict[str, dict]) -> list[dict]:
    return [dict(id=key, slices=sorted(row["slices"]), value=row["value"]) for key, row in sorted(rows.items())]


def _markdown(bundle: dict, digest: str) -> str:
    coverage = bundle["coverage"]
    scope = bundle["preflight"]["aggregate"]
    index = bundle["interface_index"]
    lines = ["# Cross-subsystem audit", "", f"Bundle SHA-256 `{digest}`  ",
             f"Plan `{bundle['plan_sha256']}`  ", f"Base `{bundle['base']}`  ",
             f"Comparison `{bundle['diff_base']}..{bundle['head']}`", "",
             f"Received {len(coverage['received'])}/{coverage['expected']} slice results. "
             f"Missing {', '.join(coverage['missing']) or 'none'}. Advisory only.",
             f"Whole diff covers {scope['changed_files']} changes (+{scope['added']}/-{scope['deleted']}). "
             f"Python coverage {scope['coverage']['status']}, {scope['unresolved_edges']} unresolved imports.",
             f"See bundle.json for the slice map and interface samples. Omitted {index['edges']['omitted']} edges "
             f"and {index['api_changes']['omitted']} signature changes. Skipped {index['api_skipped']} API paths."]
    for key, title in (("findings", "Findings"), ("boundary_notes", "Boundary notes")):
        rows = bundle[key]
        lines.extend(["", f"## {title} ({len(rows)})", ""])
        for row in rows[:40]:
            value = row["value"]
            if key == "findings":
                value = f"{value['severity']} {value['file']}:{value['line']} {value['summary']}"
            # Indent operator text as literal code, including any input that looks like markup.
            text = " ".join(value.split())
            lines.append(f"    {row['id'][:12]} {','.join(row['slices'])} {text[:240]}" + ("…" if len(text) > 240 else ""))
        if len(rows) > 40:
            lines.append(f"\n{len(rows) - 40} more in bundle.json.")
    return "\n".join(lines) + "\n"


def bundle_slices(plan: Path, results: list[Path], output: Path) -> dict:
    """Bind each submitted result to one planned patch and index identical observations across slices."""
    plan, output = plan.expanduser().absolute(), output.expanduser().absolute()
    if output.resolve().is_relative_to(plan.resolve()):
        raise ValueError("Write the audit bundle outside the review plan")
    document, shared = partitions.read_plan(plan)
    groups = {group["id"]: group["patch_sha256"] for group in document["slices"]}
    if not results:
        raise ValueError("Supply at least one slice result")
    received = {}
    packet_digests = set()
    indexes: dict[str, dict] = {"findings": {}, "boundary_notes": {}}
    remaining = 128 * 1024 * 1024
    for path in results:
        raw = read_regular_bytes(path.expanduser().absolute(), max_bytes=min(remaining, packets.MAX_PACKET_BYTES),
                                 reject_symlink_ancestors=True)
        remaining -= len(raw)
        result = parse_json(raw.decode(), "Slice result", finite=True, bounded=True)
        label = result.get("slice_id") if isinstance(result, dict) else None
        if not isinstance(label, str) or label not in groups or label in received:
            raise ValueError(f"Unknown or duplicate slice result {label!r}")
        expected = packets.slice_binding(document, shared["plan_sha256"], label, groups[label])
        if (result.keys() != expected.keys() | indexes.keys() | {"packet_sha256"} or not sha256(result["packet_sha256"])
                or any(result[key] != value for key, value in expected.items())):
            raise ValueError(f"Slice result {label} differs from the plan, commits or result contract")
        if result["packet_sha256"] in packet_digests:
            raise ValueError("Different slices cannot share a packet digest")
        packet_digests.add(result["packet_sha256"])
        received[label] = {"packet_sha256": result["packet_sha256"], "result_sha256": sha256_bytes(raw)}
        for key, index in indexes.items():
            if not isinstance(result[key], list):
                raise ValueError(f"Expected an array of {key}")
            for value in result[key]:
                if key == "findings":
                    validate(value, ledger.RESPONSE_SCHEMA["properties"]["findings"]["items"], "Slice finding")
                    if not findings.valid_file(value["file"], value["line"]):
                        raise ValueError("Invalid slice finding location")
                elif not nonblank_text(value):
                    raise ValueError("Expected a nonblank boundary note")
                row = index.setdefault(canonical_sha256(value), {"value": value, "slices": set()})
                row["slices"].add(label)
    missing = sorted(groups.keys() - received.keys())
    coverage = {"expected": len(groups), "received": sorted(received), "missing": missing, "complete": not missing}
    identity = {k: document[k] for k in ("repository_id", "object_format", "base", "diff_base", "head", "comparison")}
    bundle = {**identity, **shared, "schema_version": 1, "kind": "review-slice-bundle",
              "coverage": coverage, "results": received, **{k: _index(index) for k, index in indexes.items()}}
    raw = canonical_json_bytes(bundle)
    digest = sha256_bytes(raw)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp) / "bundle"
        stage.mkdir()
        (stage / "bundle.json").write_bytes(raw)
        (stage / "bundle.md").write_bytes(_markdown(bundle, digest).encode())
        (stage / "bundle.sha256").write_bytes(digest.encode())
        publish_directory(stage, output)
    return {"bundle_sha256": digest, "coverage": coverage, "authority_effect": "none",
            **{key: len(index) for key, index in indexes.items()}}
