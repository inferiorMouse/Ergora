"""Committed workspace deltas and the slice policy frozen at development admission."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from copy import deepcopy
from pathlib import PurePosixPath
from typing import Any, TypedDict, Unpack

from ergora.review import hygiene
from ergora.storage.git import (
    GitChange,
    GitMaterialSizeError,
    check_diff_stderr,
    classify_change_path,
    parse_diff,
    resolve_numstat,
)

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


def _inventory(changes: list[GitChange], inventory: bytes, patch: bytes) -> dict[str, Any]:
    counts: dict[str, Any] = dict.fromkeys(_FIELDS, 0)
    counts.update(files=len(changes), inventory_sha256=hashlib.sha256(inventory).hexdigest(), patch_bytes=len(patch))
    for change in changes:
        a, d = change.added, change.deleted
        if a is None or d is None:
            counts["binary_files"] += 1
            continue
        counts["total_added"] += a
        counts["total_deleted"] += d
        # A type change has one path but the link and regular file have different budgets.
        if change.status == "T" and change.after == "120000":
            counts["docs_config"] += a
            a = 0
        if change.status == "T" and change.before == "120000":
            counts["docs_config"] += d
            d = 0
        category = change.category
        if category == "prod_code":
            category = "prod"
        elif category in ("generated_or_lock", "rename_only"):
            category = "generated_or_renamed"
        if category in ("prod", "test"):
            counts[category + "_added"] += a
            counts[category + "_deleted"] += d
        else:
            counts[category] += a + d
    for prefix in ("prod", "total"):
        counts[prefix + "_changed"] = counts[prefix + "_added"] + counts[prefix + "_deleted"]
    prod = counts["prod_changed"]
    counts["test_to_code_ratio"] = (counts["test_added"] + counts["test_deleted"]) / prod if prod else None
    return counts


GitRead = Callable[[list[str]], tuple[bool, bytes, str]]


def _measure(git: GitRead, base: str | None, head: str | None) -> tuple[dict[str, Any], list[GitChange]]:
    result: dict[str, Any] = {
        **dict.fromkeys(_FIELDS), "base": base, "head": head, "inventory_sha256": None,
        "status": "unavailable", "limitations": [],
    }
    if not base or not head:
        result["limitations"].append("missing_commit_endpoint")
        return result, []

    def read(*args: str) -> bytes:
        ok, output, detail = git(list(args))
        if not ok and detail == f"git {args[0]} output exceeded byte limit":
            raise GitMaterialSizeError(detail)
        if not ok or detail:
            raise ValueError("Git blob or text numstat unavailable")
        return output

    changes = []
    ok, output, detail = git([
        "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-relative", "--diff-algorithm=myers", "-M",
        "--raw", "--no-abbrev", "--numstat", "-z", "--patch", "--binary", "--full-index", "-U3", base, head, "--",
    ])
    try:
        if not ok:
            raise ValueError("Git diff unavailable")
        check_diff_stderr(detail, result["limitations"])
        changes, inventory, patch = parse_diff(output)
        changes = resolve_numstat(changes, read)
        result.update(_inventory(changes, inventory, patch), status="ok")
    except ValueError:
        result["limitations"].append("inventory_unavailable")
    if result["binary_files"]:
        result["limitations"].append("binary_line_counts_unavailable")
    return result, changes


def _violations(row: dict, limits: dict, *, binding: bool) -> list[str]:
    return [
        key for key in sorted(limits)
        if (binding if row.get(key) is None else row[key] > limits[key])
    ]


class SliceEndpoints(TypedDict):
    start: str | None
    baseline: str | None
    head: str | None


def _budget_status(row: dict, policy: dict, name: str) -> str:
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
    row.update(budget_status=status, triggered_limits=triggered, exceeded_limits=breaches)
    return status


def _advisory(reasons: list[str], instance: str | None) -> dict[str, Any]:
    return {
        "recommended": True, "severity": "exceeded" if any(r.endswith(".exceeded") for r in reasons) else "warning",
        "reasons": reasons, **({"suggested_leaf_skill": f"{instance}=ergora-mr-compaction"} if instance else {}),
        "suggested_actions": ["split_via_review_plan", "index_with_compaction_index", "compact_with_skill",
                              "waive_or_raise_budget_if_indivisible"],
    }


def preflight_advisory(git: GitRead, *, policy: dict, head: str | None, instance: str | None = None) -> dict[str, Any] | None:
    if not (base := policy.get("review_base")) or not head:
        return None
    row, _ = _measure(git, base, head)
    status = _budget_status(row, policy, "mr")
    if status in ("warning", "exceeded"):
        return {**_advisory([f"mr.{status}"], instance), "preflight": True}
    return None


TestReader = Callable[[list[hygiene.Change], hygiene.Summary], None]


def _test_changes(changes: list[GitChange], summary: hygiene.Summary) -> list[hygiene.Change]:
    ordinary = {"100644", "100755"}
    candidates = []
    for change in changes:
        if change.status == "D" or change.category == "rename_only":
            continue
        path = change.last.decode(errors="surrogateescape")
        if change.after not in ordinary:
            if path.endswith(".py") and classify_change_path(path) == "test":
                summary.skip("non-regular-test-file", path)
            continue
        has_base = change.status != "A" and change.before in ordinary and change.first.endswith(b".py")
        churn = (change.added or 0) + (change.deleted or 0)
        candidates.append(hygiene.Change(path, change.old if has_base else None, change.new, churn))
    return hygiene.select_paths(candidates, summary)


def _round_hygiene(row: dict, changes: list[GitChange], read_tests: TestReader | None) -> dict:
    summary = hygiene.Summary()
    if row["status"] != "ok":
        summary.skip("inventory-unavailable")
    else:
        selected = _test_changes(changes, summary)
        if selected and read_tests is None:
            for change in selected:
                if change.path.endswith(".py"):
                    summary.skip("blob-unavailable", change.path)
        elif selected and read_tests is not None:
            read_tests(selected, summary)
    return summary.report()


def change_metrics(
    git: GitRead, *, policy: dict | None = None, instance: str | None = None,
    read_tests: TestReader | None = None, **endpoints: Unpack[SliceEndpoints],
) -> dict[str, Any]:
    """Measure each endpoint pair once, applying the frozen thresholds independently."""
    policy = policy or development_policy({})
    bases = {"round": endpoints["start"], "cumulative": endpoints["baseline"]}
    if policy["review_base"]:
        bases["mr"] = policy["review_base"]
    first, round_changes = _measure(git, bases["round"], endpoints["head"])
    cache = {bases["round"]: first}
    metrics: dict[str, Any] = {"schema_version": 1}
    reasons = []
    for name, base in bases.items():
        if base not in cache:
            cache[base], _ = _measure(git, base, endpoints["head"])
        row = metrics[name] = dict(cache[base])
        status = _budget_status(row, policy, name)
        if status in ("warning", "exceeded"):
            reasons.append(f"{name}.{status}")
    if reasons:
        metrics["compaction_advisory"] = _advisory(reasons, instance)
    metrics["round"]["test_hygiene"] = _round_hygiene(metrics["round"], round_changes, read_tests)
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
    metrics = current_metrics(run)
    if not any(metrics) and not any(any(current_metrics(past)) for past in run.get("round_history", ())):
        return run.get("admission", {}).get("preflight_compaction_advisory")
    advisories = [m["compaction_advisory"] for m in metrics if "compaction_advisory" in m]
    return max(advisories, key=lambda a: a.get("severity") == "exceeded", default=None)


def _inline(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())


def format_advisory_line(advisory: dict[str, Any]) -> str:
    stage = "preflight " if advisory.get("preflight") else ""
    hint = _inline(advisory.get("suggested_leaf_skill"))
    skill = f" | --leaf-skill {hint}" if hint else ""
    raw = advisory.get("reasons")
    reasons = ", ".join(filter(None, map(_inline, raw))) if isinstance(raw, list) else ""
    severity = _inline(advisory.get("severity")) or "unknown"
    return (f"  Compaction {stage}{severity} ({reasons}){skill} | "
            "ergora run review compaction-index | ergora run review plan")
