"""Committed workspace deltas and the slice policy frozen at development admission."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from copy import deepcopy
from pathlib import PurePosixPath
from typing import Any

_SCOPES = ("round", "cumulative", "mr")
_DEFAULTS = {
    "advisory": {"prod_changed": 600, "total_changed": 1200, "files": 12, "patch_bytes": 100000},
    "warning": {"prod_changed": 1500, "total_changed": 2500, "files": 25, "patch_bytes": 150000},
}
_FIELDS = (
    "prod_added", "prod_deleted", "prod_changed", "test_added", "test_deleted",
    "docs_config", "generated_or_renamed", "total_added", "total_deleted", "total_changed",
    "files", "binary_files", "patch_bytes", "test_to_code_ratio",
)


def _ceilings(value: Any, label: str, base: str | None) -> None:
    if not isinstance(value, dict) or not value or value.keys() - _SCOPES:
        raise ValueError(f"{label} requires nonempty round, cumulative or mr ceilings")
    if "mr" in value and not base:
        raise ValueError(f"{label}.mr requires review_base")
    for scope, row in value.items():
        if (not isinstance(row, dict) or not row or row.keys() - _DEFAULTS["advisory"].keys()
                or any(type(n) is not int or n < 0 for n in row.values())):
            raise ValueError(f"Invalid {label}.{scope} slice ceilings")


def development_policy(extra: dict) -> dict:
    """Validate only reserved development keys. Unrelated root inputs remain untouched."""
    base = extra.get("review_base")
    if "review_base" in extra and (not isinstance(base, str) or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", base)):
        raise ValueError("inputs.extra.review_base requires a full commit OID")
    scope = extra.get("scope", [])
    if not isinstance(scope, list) or any(
        not isinstance(p, str) or not p.strip() or "\0" in p or "\\" in p or p.startswith("/")
        or ".." in PurePosixPath(p).parts or ".git" in PurePosixPath(p).parts for p in scope
    ):
        raise ValueError("inputs.extra.scope requires repository-relative path prefixes")
    soft = extra.get("slice_budget", {})
    if "slice_budget" in extra:
        # A direct scope map overrides the advisory row. Named rows can also tune warnings.
        if isinstance(soft, dict) and soft and soft.keys() <= _DEFAULTS.keys():
            for level, value in soft.items():
                _ceilings(value, f"slice_budget.{level}", base)
        else:
            _ceilings(soft, "slice_budget", base)
            soft = {"advisory": soft}
    hard = extra.get("hard_constraints")
    caps = {}
    if isinstance(hard, dict) and "slice" in hard:
        caps = hard["slice"]
        _ceilings(caps, "hard_constraints.slice", base)
    return deepcopy({
        "review_base": base, "scope": scope, "caps": caps,
        "thresholds": {
            level: {name: defaults | soft.get(level, {}).get(name, {}) for name in _SCOPES}
            for level, defaults in _DEFAULTS.items()
        },
    })


def _category(path: bytes, renamed: bool) -> str:
    parts = path.lower().split(b"/")
    name = parts[-1]
    if (renamed or b"generated" in parts or b".generated." in name
            or name.endswith((b".lock", b".min.js", b".min.css", b"_pb2.py"))
            or name in (b"package-lock.json", b"code_map.md")):
        return "generated_or_renamed"
    if (any(p in (b"test", b"tests", b"__tests__") for p in parts)
            or name.startswith(b"test_") or name.endswith((b"_test.py", b"_test.go"))
            or b".test." in name or b".spec." in name):
        return "test"
    if (b"docs" in parts or b".github" in parts
            or name.endswith((b".md", b".rst", b".toml", b".ini", b".json", b".yaml", b".yml", b".cfg"))):
        return "docs_config"
    return "prod"


def _inventory(raw: bytes, numstat: bytes) -> dict[str, Any]:
    """Consume NUL records in Git order, including both paths of renames and type changes."""
    counts: dict[str, Any] = dict.fromkeys(_FIELDS, 0)
    counts["inventory_sha256"] = hashlib.sha256(raw + b"\0" + numstat).hexdigest()
    records = iter(raw.split(b"\0"))
    stats = iter(numstat.split(b"\0"))
    for meta in records:
        if not meta:
            break
        renamed = meta.split()[-1].startswith(b"R")
        old = next(records)
        path = next(records) if renamed else old
        added, deleted, target = next(stats).split(b"\t", 2)
        if renamed and not target and next(stats) == old:
            target = next(stats)
        if not path or path != target:
            raise ValueError("Git inventories disagree")
        counts["files"] += 1
        if added == deleted == b"-":
            counts["binary_files"] += 1
            continue
        a, d = int(added), int(deleted)
        counts["total_added"] += a
        counts["total_deleted"] += d
        category = _category(path, renamed)
        if category in ("prod", "test"):
            counts[category + "_added"] += a
            counts[category + "_deleted"] += d
        else:
            counts[category] += a + d
    if next(stats) or next(stats, None) is not None:
        raise ValueError("Unexpected numstat entry")
    for prefix in ("prod", "total"):
        counts[prefix + "_changed"] = counts[prefix + "_added"] + counts[prefix + "_deleted"]
    prod = counts["prod_changed"]
    counts["test_to_code_ratio"] = (counts["test_added"] + counts["test_deleted"]) / prod if prod else None
    return counts


GitRead = Callable[[list[str]], tuple[bool, bytes, str]]


def _measure(git: GitRead, base: str | None, head: str | None) -> dict[str, Any]:
    result: dict[str, Any] = {
        **dict.fromkeys(_FIELDS), "base": base, "head": head, "inventory_sha256": None,
        "status": "unavailable", "limitations": [],
    }
    if not base or not head:
        result["limitations"].append("missing_commit_endpoint")
        return result

    def diff(*options: str) -> bytes:
        ok, output, _ = git([
            "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--diff-algorithm=myers",
            "-M", *options, base, head, "--",
        ])
        if not ok:
            raise ValueError("Git diff unavailable")
        return output

    try:
        result.update(_inventory(diff("--raw", "--no-abbrev", "-z"), diff("--numstat", "-z")))
    except (ValueError, StopIteration):
        result["limitations"].append("inventory_unavailable")
        return result
    if result["binary_files"]:
        result["limitations"].append("binary_line_counts_unavailable")
    try:
        result["patch_bytes"] = len(diff("--patch", "--binary", "--full-index", "-U3"))
    except ValueError:
        result.update(status="partial", patch_bytes=None)
        result["limitations"].append("patch_bytes_unavailable")
    else:
        result["status"] = "ok"
    return result


def _violations(row: dict, limits: dict, *, binding: bool) -> list[str]:
    return [
        key for key in sorted(limits)
        if (binding if row.get(key) is None else row[key] > limits[key])
    ]


def change_metrics(
    git: GitRead, *, start: str | None, baseline: str | None, head: str | None, policy: dict | None = None,
) -> dict[str, Any]:
    """Measure each endpoint pair once, applying the frozen thresholds independently."""
    policy = policy or development_policy({})
    bases = {"round": start, "cumulative": baseline}
    if policy["review_base"]:
        bases["mr"] = policy["review_base"]
    cache = {}
    metrics: dict[str, Any] = {"schema_version": 1}
    reasons = []
    exceeded = False
    for name, base in bases.items():
        if base not in cache:
            cache[base] = _measure(git, base, head)
        row = metrics[name] = dict(cache[base])
        triggered = []
        status = "ok"
        for level in ("advisory", "warning"):
            hits = _violations(row, policy["thresholds"][level][name], binding=False)
            if hits:
                triggered.extend(f"{level}.{key}" for key in hits)
                status = level
        breaches = _violations(row, policy["caps"].get(name, {}), binding=True)
        if breaches:
            status = "exceeded"
            exceeded = True
        row.update(budget_status=status, triggered_limits=triggered, exceeded_limits=breaches)
        if status in ("warning", "exceeded"):
            reasons.append(f"{name}.{status}")
    if reasons:
        metrics["compaction_advisory"] = {
            "recommended": True, "severity": "exceeded" if exceeded else "warning", "reasons": reasons,
            "suggested_leaf_skill": "root/develop=ergora-mr-compaction",
            "suggested_actions": ["split_via_review_plan", "compact_with_skill", "waive_or_raise_budget_if_indivisible"],
        }
    return metrics


def current_metrics(run: dict) -> list[dict]:
    return [(node["workspace_receipt"].get("change_metrics") or {})
            for node in run.get("node_states", {}).values() if node.get("workspace_receipt")]


def budget_exceeded(run: dict) -> bool:
    """Check measured values against admission, including missing binding measurements."""
    policy = run.get("admission", {}).get("slice_policy", {})
    if not policy.get("caps"):
        return False
    return any(
        _violations(metrics.get(scope, {}), caps, binding=True)
        for metrics in current_metrics(run) or [{}] for scope, caps in policy["caps"].items()
    )


def status_advisory(run: dict) -> dict | None:
    advisories = [m["compaction_advisory"] for m in current_metrics(run) if "compaction_advisory" in m]
    return max(advisories, key=lambda a: a["severity"] == "exceeded", default=None)
