"""Host-projected per-leaf input scoping for reviewer factual manifests and blind problem briefs."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from ergora.autopilot.policy import profiles
from ergora.autopilot.state import _counterfactual, _rounds
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.receipts import acceptance
from ergora.definitions import evidence_report, graph_contracts
from ergora.definitions import workflows as workflow_definitions
from ergora.identity import canonical_sha256, sha256_bytes
from ergora.review import ledger, preflight, tiering
from ergora.storage.assets import parse_json

PROJECTION_POLICY_V1 = "leaf-projection-v1"
PROJECTION_DEFAULT = "default"
PROJECTION_REVIEWER_FACTUAL = "reviewer_factual_manifest"
PROJECTION_BLIND_PROBLEM_BRIEF = "blind_problem_brief"
PROJECTION_FACT_RICH_NARRATIVE_BLIND = "fact_rich_narrative_blind"
PROJECTION_LEAD_CALIBRATION = "lead_calibration"

PROJECTION_MODES = workflow_definitions.LEAF_PROJECTION_MODES
_BLIND_PROJECTION_MODES = frozenset({PROJECTION_BLIND_PROBLEM_BRIEF, PROJECTION_FACT_RICH_NARRATIVE_BLIND})

_PRESET_ALLOWED_OVERRIDES = workflow_definitions.PRESET_ALLOWED_PROJECTION_OVERRIDES

REVIEWER_MANIFEST_HEADING = "Reviewer Factual Manifest (Host-Projected):"
BLIND_BRIEF_HEADING = "Problem Brief (Host-Projected, Blind):"
ACCEPTANCE_CHECKLIST_HEADING = "Acceptance Checklist (Host-Frozen, Read-Only):"
ADVISORY_HEADING = "Advisory Blocker Handoffs (read-only; authority_effect=none):"
FEEDBACK_HEADING = "Feedback & Revision Notes:"
_FACTUAL_EXTRA_KEYS = frozenset({
    "acceptance_ref",
    "author_confidence",
    "author_narrative",
    "author_narrative_attachments",
    "author_rationale",
    "binding_clarifications",
    "candidate_subject",
    "check_receipts",
    "checks",
    "hard_constraints",
    "incumbent",
    "incumbent_config",
    "incumbent_digest",
    "launch_script",
    "measurement",
    "measurement_claims",
    "scope",
})

_ADVICE_KEYS = frozenset({"recalled_lessons", "sibling_pointers", "neutral_premise_cards", "shared_library"})
_MODE_A_EXCLUDED_KEYS = _ADVICE_KEYS | {"hardware"}

_AUTHOR_NARRATIVE_KEYS = frozenset({
    "advisory_observations",
    "environment_incidents",
    "advisory_blocker_handoffs",
    "author_confidence",
    "author_narrative",
    "author_notes",
    "author_rationale",
    "confidence",
    "suggested_findings",
    "writer_preference",
    "competing_answers",
    "peer_answers",
})

_RESERVED_CHECK_FIELD_KEYS = frozenset({
    "authority_effect",
    "certifies_candidate",
    "check_receipts",
    "checks",
    "diagnostic",
    "host_check_receipts",
    "provenance",
})

_REVIEWER_FORBIDDEN_NESTED_KEYS = _MODE_A_EXCLUDED_KEYS | _AUTHOR_NARRATIVE_KEYS | _RESERVED_CHECK_FIELD_KEYS

_BLIND_FORBIDDEN_KEYS = frozenset({
    "candidate_subject",
    "flag",
    "flags",
    "incumbent",
    "incumbent_config",
    "incumbent_digest",
    "incumbent_flags",
    "knob",
    "knobs",
    "launch_args",
    "launch_command",
    "launch_script",
    "prior_review",
    "round_history",
    "trajectory",
})

_POLICY_EXTRA_KEYS = frozenset({
    "attachment_scopes",
    "author_narrative_attachments",
    "leaf_projections",
    "review_scope",
})

_PROJECTION_INTERNAL_EXTRA_KEYS = _POLICY_EXTRA_KEYS | _ADVICE_KEYS | frozenset({"problem_brief"})

_ALLOWED_CLARIFICATION_SOURCES = ("user", "spec")
_CLARIFICATION_DELIMITERS = ("#", ":", "/", "-", ".", "_")

REVIEWER_ALLOWED_FEEDBACK_SOURCES = frozenset({
    "checkpoint",
    "host",
    "independent-reviewer",
    "operator",
    "operator-acceptance",
    "operator-checkpoint",
    "operator-extend",
    "operator-guidance",
    "operator-rollback",
    "spec",
    "user",
})


def _loop_feedback_allowed_for_reviewer(run: dict[str, Any] | None) -> bool:
    if not isinstance(run, dict):
        return False
    loop_cfg = (run.get("config") or {}).get("loop")
    if not isinstance(loop_cfg, dict):
        return False
    if "benchmark" in loop_cfg:
        return True
    feedback_node = loop_cfg.get("feedback_node")
    if not isinstance(feedback_node, str) or not feedback_node:
        return False
    leaf = next(
        (item for item in run.get("leaves", ()) if isinstance(item, dict) and item.get("path") == feedback_node),
        None,
    )
    return isinstance(leaf, dict) and leaf.get("role") in ("reviewer", "supervisor")


def feedback_note_visible_for_reviewer(note: Any, *, run: dict[str, Any] | None = None) -> bool:
    """Allow only explicitly attributed operator/user/spec/host/reviewer notes on projected reviewers."""
    if not isinstance(note, dict):
        return False
    source = note.get("source")
    if not isinstance(source, str) or not source:
        return False
    if source == "loop-feedback":
        return _loop_feedback_allowed_for_reviewer(run)
    return source in REVIEWER_ALLOWED_FEEDBACK_SOURCES or bool(re.fullmatch(r"operator-[^\s\x00-\x1f\x7f]+", source))


def render_advisory_blocker_lines(blockers: list[dict[str, Any]]) -> list[str]:
    if not blockers:
        return []
    lines = ["", ADVISORY_HEADING]
    for item in blockers:
        needed = f" | needed={item['needed_result']}" if item.get("needed_result") else ""
        lines.append(
            f"- [{item.get('source', 'current_round')} r{item['round']} a{item['attempt']}] "
            f"{item['producer_leaf']} -> {item['suggested_direction']}: {item['blocker']}"
            f"{needed} (evidence_ref={item['evidence_ref']}, authority_effect=none)"
        )
    return lines


_FINDING_PRIORITY = re.compile(r"(?:[0-9]+[.)])?[\s#>*+_\[`-]*P([0-9])(?=\b|_+\b)", re.IGNORECASE)
_FINDING_SECTION = re.compile(r"#{1,6}(?:\s|$)|[\w\s*+>\[\]`-]+[:：](?!//)")


def _feedback_lines(text: str):
    """Keep fenced repros verbatim, including headings or priority labels in example output."""
    fence = ""
    for line in text.splitlines():
        label = line.lstrip()
        if fence:
            if label.startswith(fence) and not label.rstrip().strip(fence[0]):
                fence = ""
            label = ""
        elif marker := re.match(r"`{3,}|~{3,}", label):
            fence = marker[0]
            label = ""
        yield line, label


def split_reviewer_feedback(text: str) -> tuple[str, str]:
    """Return unresolved blockers and the remaining, evictable review context."""
    if text.lstrip().startswith("{"):
        try:
            payload = parse_json(text, "Review feedback", bounded=True, finite=True)
        except (ValueError, RecursionError):
            payload = None
        if isinstance(payload, dict):
            findings = payload.get("findings")
            if not isinstance(findings, list):
                return "", text
            required, other = [], []
            for row in findings:
                if isinstance(row, dict) and (row.get("severity") in ("P0", "P1") or row.get("priority") in ("P0", "P1")):
                    if row.get("status") != "resolved":
                        required.append(json.dumps(row, ensure_ascii=False, separators=(",", ":")))
                else:
                    other.append(row)
            payload["findings"] = other
            has_context = any(value not in (None, "", [], {}) for value in payload.values())
            context = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) if has_context else ""
            return "\n".join(required), context
    blockers, narrative = [], []
    in_blocker = False
    finding_depth = 0
    has_body = False
    pending_notes = None
    for line, label in _feedback_lines(text):
        priority = _FINDING_PRIORITY.match(label)
        # A following section or labelled field makes these Notes part of
        # the open finding. Keep the entire intervening text with it.
        if pending_notes is not None and not priority and _FINDING_SECTION.match(label):
            blockers.extend(narrative[pending_notes:])
            del narrative[pending_notes:]
            pending_notes = None
            in_blocker = True
        if in_blocker and not priority:
            # Only a separate Notes section after the body closes a finding.
            # A nested heading or the first paragraph can still introduce the trigger or fix.
            notes = re.fullmatch(r"(#{1,6})\s+Notes\s*:?\s*", label, re.IGNORECASE)
            if not notes or not has_body or (finding_depth and len(notes[1]) > finding_depth):
                blockers.append(line)
                has_body = has_body or bool(line.strip())
                continue
            pending_notes = len(narrative)
        if priority:
            pending_notes = None
            finding_depth = len(label) - len(label.lstrip("#"))
            has_body = False
            in_blocker = priority[1] in ("0", "1")
        elif re.match(r"#{1,6}(?:\s|$)", line.lstrip()):
            in_blocker = False
        (blockers if in_blocker else narrative).append(line)
    return "\n".join(blockers).rstrip(), "\n".join(narrative).strip()


def reviewer_blockers(text: str) -> str:
    return split_reviewer_feedback(text)[0]


def binding_note(note: dict) -> bool:
    """Only generated narrative is expendable. Keep unresolved high-priority findings in full."""
    if note.get("source") not in ("loop-feedback", "independent-reviewer"):
        return True
    if note.get("status") in ("resolved", "superseded"):
        return False
    return note.get("binding") is True or note.get("severity") in ("P0", "P1") or note.get("priority") in ("P0", "P1")


def dispatch_notes(run: dict, leaf: dict) -> list[dict]:
    """Replace accumulated experiment reviews with the ledger before both prompt sizing passes."""
    notes: list[dict] = [
        note for note in (run.get("feedback_notes") or ())
        if not (note.get("source") == "independent-reviewer" and note.get("status") == "superseded")
    ]
    if not (slots := _rounds.trial_slots(run)):
        return notes
    return [note for note in notes if note["source"] != "independent-reviewer" or binding_note(note)
            or (leaf["path"] != slots.planner and note["round"] == run["round"])]


def render_factual_tail_lines(run: dict[str, Any], leaf: dict[str, Any]) -> list[str]:
    """Render the host-filtered advisory and feedback tail for a factual reviewer leaf."""
    advisories = [
        item for item in (run.get("advisory_blocker_handoffs") or ())
        if isinstance(item, dict) and feedback_note_visible_for_reviewer(item, run=run)
    ]
    lines = render_advisory_blocker_lines(advisories)
    notes = [
        note for note in dispatch_notes(run, leaf)
        if isinstance(note, dict) and feedback_note_visible_for_reviewer(note, run=run)
    ]
    if notes:
        lines.extend(["", FEEDBACK_HEADING])
        lines.extend(f"- [round {note['round']} / {note['source']}] {note['note']}" for note in notes)
    return lines


def render_factual_tail_bytes(run: dict[str, Any], leaf: dict[str, Any]) -> bytes:
    lines = render_factual_tail_lines(run, leaf)
    return ("\n".join(lines) + "\n").encode("utf-8") if lines else b""


def factual_tail_sha256(run: dict[str, Any], leaf: dict[str, Any]) -> str:
    return hashlib.sha256(render_factual_tail_bytes(run, leaf)).hexdigest()


def reduced_feedback(run: dict, leaf: dict):
    """Generate exactly the permitted reductions for live fitting and reservation replay."""
    notes = dispatch_notes(run, leaf)
    for source in ("loop-feedback", "independent-reviewer"):
        for note in list(notes):
            if note["source"] == source and not binding_note(note):
                notes = [item for item in notes if item is not note]
                yield {**run, "feedback_notes": notes}


def allowed_factual_tail_digests(run: dict[str, Any], leaf: dict[str, Any]) -> set[str]:
    return {factual_tail_sha256(run, leaf), *(factual_tail_sha256(candidate, leaf)
                                              for candidate in reduced_feedback(run, leaf))}


_MAX_EVIDENCE_REF_LEN = 256
_MAX_DIAGNOSTIC_LEN = 4096
_CHECK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}$")
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_FULL_COMMIT_RE = re.compile(r"^(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})$")
_SUBJECT_DIGEST_RE = re.compile(
    r"^(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64}|(?:sha256|workspace-capture):[a-fA-F0-9]{64})$"
)
_ALLOWED_CHECK_STATUSES = frozenset({"passed", "failed", "blocked", "skipped", "error", "unknown"})
_ALLOWED_CHECK_SOURCES = frozenset({"host", "ci", "author", "reviewer", "operator", "external", "unknown"})
_UNSET: Any = object()


@dataclass(frozen=True)
class LeafProjection:
    """Host-enforced input visibility policy for a single Autopilot leaf."""

    mode: str
    force_text_only: bool = False
    strip_upstream_narrative: bool = False
    strip_context_files: bool = False
    strip_operator_evidence: bool = False
    strip_repo_view: bool = False
    strip_source_excerpts: bool = False
    strip_benchmark_incumbent: bool = False


_DEFAULT_PROJECTION = LeafProjection(mode=PROJECTION_DEFAULT)
_REVIEWER_PROJECTION = LeafProjection(
    mode=PROJECTION_REVIEWER_FACTUAL,
    strip_upstream_narrative=True,
)
_BLIND_BRIEF_PROJECTION = LeafProjection(
    mode=PROJECTION_BLIND_PROBLEM_BRIEF,
    force_text_only=True,
    strip_upstream_narrative=True,
    strip_context_files=True,
    strip_operator_evidence=True,
    strip_repo_view=True,
    strip_source_excerpts=True,
    strip_benchmark_incumbent=True,
)
_FACT_RICH_NARRATIVE_BLIND_PROJECTION = LeafProjection(
    mode=PROJECTION_FACT_RICH_NARRATIVE_BLIND,
    force_text_only=False,
    strip_upstream_narrative=True,
    strip_context_files=True,
    strip_operator_evidence=True,
    strip_repo_view=False,
    strip_source_excerpts=True,
    strip_benchmark_incumbent=True,
)
_LEAD_CALIBRATION_PROJECTION = LeafProjection(mode=PROJECTION_LEAD_CALIBRATION)

_PROJECTION_BY_MODE: dict[str, LeafProjection] = {
    PROJECTION_DEFAULT: _DEFAULT_PROJECTION,
    PROJECTION_REVIEWER_FACTUAL: _REVIEWER_PROJECTION,
    PROJECTION_BLIND_PROBLEM_BRIEF: _BLIND_BRIEF_PROJECTION,
    PROJECTION_FACT_RICH_NARRATIVE_BLIND: _FACT_RICH_NARRATIVE_BLIND_PROJECTION,
    PROJECTION_LEAD_CALIBRATION: _LEAD_CALIBRATION_PROJECTION,
}


def require_projection_policy(run: dict[str, Any]) -> None:
    policy = run.get("projection_policy")
    if policy != PROJECTION_POLICY_V1:
        raise ValueError(f"Unsupported projection_policy: {policy!r}")


def _config_extra(config_or_run: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    has_config = isinstance(config_or_run.get("config"), dict) or isinstance(config_or_run.get("inputs"), dict)
    config = config_or_run.get("config") if isinstance(config_or_run.get("config"), dict) else config_or_run
    inputs = config.get("inputs") if isinstance(config, dict) else None
    extra = inputs.get("extra") if isinstance(inputs, dict) else None
    return has_config, (extra if isinstance(extra, dict) else {})


def _context_extra(config_or_run: dict[str, Any]) -> dict[str, Any]:
    initial = config_or_run.get("initial_context")
    return initial["extra"] if isinstance(initial, dict) and isinstance(initial.get("extra"), dict) else {}


def _extract_policy_extra(config_or_run: dict[str, Any]) -> dict[str, Any]:
    """Resolve the single authoritative policy mapping, failing closed on config/context divergence."""
    has_config, cfg_extra = _config_extra(config_or_run)
    ctx_extra = _context_extra(config_or_run)
    if has_config:
        for key in sorted(_POLICY_EXTRA_KEYS):
            if key in ctx_extra:
                if key not in cfg_extra:
                    raise ValueError(f"{key} declared in initial_context.extra without matching config.inputs.extra")
                if cfg_extra[key] != ctx_extra[key]:
                    raise ValueError(f"Conflicting {key} between config.inputs.extra and initial_context.extra")
        return cfg_extra
    return ctx_extra


def _extract_extra(config_or_run: dict[str, Any]) -> dict[str, Any]:
    """Resolve factual inputs extra while keeping config.inputs.extra authoritative for all policy keys."""
    has_config, cfg_extra = _config_extra(config_or_run)
    ctx_extra = _context_extra(config_or_run)
    if not has_config:
        return ctx_extra
    if not ctx_extra:
        return cfg_extra
    policy_extra = _extract_policy_extra(config_or_run)
    merged = {**cfg_extra, **ctx_extra}
    for key in _POLICY_EXTRA_KEYS:
        if key in policy_extra:
            merged[key] = policy_extra[key]
        else:
            merged.pop(key, None)
    return merged


def canonical_attachment_path(raw: str, *, reject_parent: bool = False) -> str:
    """Canonicalize a relative POSIX attachment path while preserving dotfiles and handling '..' safely."""
    cleaned = raw.strip().replace("\\", "/")
    if cleaned.startswith("/") or re.match(r"^[A-Za-z]:", cleaned):
        raise ValueError(f"Absolute path is forbidden in attachment policy path: {raw!r}")
    if not cleaned:
        return ""
    stack: list[str] = []
    for part in cleaned.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if reject_parent:
                raise ValueError(f"Parent path segment '..' is forbidden in attachment policy path: {raw!r}")
            if not stack:
                raise ValueError(f"Attachment path escapes root via '..': {raw!r}")
            stack.pop()
            continue
        stack.append(part)
    return "/".join(stack)


_ALLOWED_SCOPE_RULE_KEYS = frozenset({"exclude_projections", "audience"})


def _validate_scope_rule(raw_key: Any, rule: Any) -> str:
    if not isinstance(raw_key, str) or not (canon_key := canonical_attachment_path(raw_key, reject_parent=True)):
        raise ValueError(f"Invalid attachment_scopes path key: {raw_key!r}")
    if not isinstance(rule, dict):
        raise ValueError(f"attachment_scopes rule for {raw_key!r} must be a mapping")
    if unknown := set(rule) - _ALLOWED_SCOPE_RULE_KEYS:
        raise ValueError(f"Unknown attachment_scopes rule field(s) for {raw_key!r}: {sorted(unknown)}")
    if not rule or (rule.get("exclude_projections") is None and rule.get("audience") is None):
        raise ValueError(f"attachment_scopes rule for {raw_key!r} must declare exclude_projections or audience")
    if "exclude_projections" in rule and rule["exclude_projections"] is not None:
        excluded = rule["exclude_projections"]
        if not isinstance(excluded, list) or not all(isinstance(m, str) and m in PROJECTION_MODES for m in excluded):
            raise ValueError(f"attachment_scopes[{raw_key!r}].exclude_projections must be a list of valid projection modes")
    if "audience" in rule and rule["audience"] is not None:
        audience = rule["audience"]
        valid_str = isinstance(audience, str) and bool(audience.strip())
        valid_list = isinstance(audience, list) and all(isinstance(a, str) and bool(a.strip()) for a in audience)
        if not (valid_str or valid_list):
            raise ValueError(f"attachment_scopes[{raw_key!r}].audience must be a non-empty string or list of strings")
    return canon_key


def _validate_attachment_policy(extra: dict[str, Any]) -> None:
    if "author_narrative_attachments" in extra and extra["author_narrative_attachments"] is not None:
        raw_narr = extra["author_narrative_attachments"]
        if not isinstance(raw_narr, list):
            raise ValueError("inputs.extra.author_narrative_attachments must be a list of relative paths")
        for item in raw_narr:
            if not isinstance(item, str) or not canonical_attachment_path(item, reject_parent=True):
                raise ValueError(f"Invalid author_narrative_attachments entry: {item!r}")
    if "attachment_scopes" in extra and extra["attachment_scopes"] is not None:
        raw_scopes = extra["attachment_scopes"]
        if not isinstance(raw_scopes, dict):
            raise ValueError("inputs.extra.attachment_scopes must be a mapping")
        seen_canonical: dict[str, str] = {}
        for raw_key, rule in raw_scopes.items():
            canon_key = _validate_scope_rule(raw_key, rule)
            if canon_key in seen_canonical:
                raise ValueError(
                    f"Duplicate attachment_scopes rules for canonical path {canon_key!r}: "
                    f"{seen_canonical[canon_key]!r} and {raw_key!r}"
                )
            seen_canonical[canon_key] = raw_key


def _extract_projection_mode_value(raw: Any, label: str) -> str:
    mode = raw.get("mode") if isinstance(raw, dict) else raw
    if not isinstance(mode, str) or mode not in PROJECTION_MODES:
        raise ValueError(f"Unsupported leaf input projection for {label}: {mode!r}")
    return mode


def declared_projection_mode(
    config_or_run: dict[str, Any],
    leaf_path: str,
    leaf: dict[str, Any] | None = None,
) -> str | None:
    """Resolve an explicitly declared leaf projection mode from run/config inputs.extra.leaf_projections."""
    extra = _extract_policy_extra(config_or_run)
    if "leaf_projections" not in extra or extra["leaf_projections"] is None:
        return None
    raw_map = extra["leaf_projections"]
    if not isinstance(raw_map, dict):
        raise ValueError("inputs.extra.leaf_projections must be a mapping")
    raw_short = leaf.get("short_path") if isinstance(leaf, dict) else None
    short = raw_short if isinstance(raw_short, str) else leaf_path.removeprefix("root/")
    full_mode = _extract_projection_mode_value(raw_map[leaf_path], leaf_path) if leaf_path in raw_map else None
    short_mode = (
        _extract_projection_mode_value(raw_map[short], short)
        if short != leaf_path and short in raw_map
        else None
    )
    if full_mode is not None and short_mode is not None and full_mode != short_mode:
        raise ValueError(
            f"Conflicting leaf input projections for {leaf_path} ({full_mode!r}) and {short} ({short_mode!r})"
        )
    return full_mode if full_mode is not None else short_mode


def _leaf_identity_keys(leaves: list[dict[str, Any]]) -> tuple[set[str], set[str]]:
    eligible: set[str] = set()
    capabilities: set[str] = set()
    for leaf in leaves:
        path = leaf.get("path")
        if not isinstance(path, str) or not path:
            continue
        raw_short = leaf.get("short_path")
        short = raw_short if isinstance(raw_short, str) and raw_short else path.removeprefix("root/")
        bucket = capabilities if "capability" in leaf else eligible
        bucket.add(path)
        bucket.add(short)
    return eligible, capabilities


_LIVE_WORKSPACE_MODES = frozenset({"workspace", "workspace-ro", "workspace-task-mcp"})


def _leaf_has_live_workspace_access(
    config: dict[str, Any],
    leaf: dict[str, Any],
    projection: LeafProjection,
) -> bool:
    if "capability" in leaf or projection.mode in _BLIND_PROJECTION_MODES:
        return False
    override = (config.get("routing") or {}).get("node_overrides", {}).get(leaf["path"])
    mode = override["mode"] if isinstance(override, dict) and isinstance(override.get("mode"), str) else str(config.get("mode") or "")
    return mode in _LIVE_WORKSPACE_MODES or ws_identity.workspace_authorized(config, leaf)


def _attachment_allowed_by_policy(
    extra: dict[str, Any],
    leaf: dict[str, Any],
    projection: LeafProjection,
    name: str,
    match_spec: tuple[bool, tuple[bool, bool, tuple[str, ...]]] = (False, (False, False, ())),
) -> bool:
    ambiguous_dir, match_opts = match_spec
    canon_name = canonical_attachment_path(name)
    canon_base = PurePosixPath(canon_name).name if canon_name else ""
    if projection.mode in (PROJECTION_REVIEWER_FACTUAL, PROJECTION_FACT_RICH_NARRATIVE_BLIND):
        narrative_names = extra.get("author_narrative_attachments")
        if isinstance(narrative_names, list) and any(
            _attachment_pattern_matches(
                canonical_attachment_path(entry, reject_parent=True),
                canon_name,
                canon_base,
                ambiguous_dir=ambiguous_dir,
                match_opts=match_opts,
            )
            for entry in narrative_names
        ):
            return False
    scopes = extra.get("attachment_scopes")
    if isinstance(scopes, dict):
        for rule in _matching_scope_rules(
            scopes, canon_name, canon_base, ambiguous_dir=ambiguous_dir, match_opts=match_opts,
        ):
            excluded = rule.get("exclude_projections")
            if isinstance(excluded, list) and projection.mode in excluded:
                return False
            if not _matches_audience(rule.get("audience"), leaf, projection):
                return False
    return True


def _validate_live_workspace_exclusions(
    run: dict[str, Any],
    leaves: list[dict[str, Any]],
    extra: dict[str, Any],
    projections: dict[str, LeafProjection],
) -> None:
    raw_cfg = run.get("config")
    config: dict[str, Any] = raw_cfg if isinstance(raw_cfg, dict) else {}
    raw_scopes = extra.get("attachment_scopes")
    scopes: dict[str, Any] = raw_scopes if isinstance(raw_scopes, dict) else {}
    raw_narr = extra.get("author_narrative_attachments")
    narr: list[Any] = raw_narr if isinstance(raw_narr, list) else []
    if not scopes and not narr:
        return
    for leaf in leaves:
        proj = projections[leaf["path"]]
        if not _leaf_has_live_workspace_access(config, leaf, proj):
            continue
        if proj.mode == PROJECTION_REVIEWER_FACTUAL and narr:
            raise ValueError(
                f"Leaf {leaf['path']} has live workspace access and cannot enforce author_narrative_attachments exclusion"
            )
        for raw_key in scopes:
            if not _attachment_allowed_by_policy(extra, leaf, proj, raw_key):
                raise ValueError(
                    f"Leaf {leaf['path']} has live workspace access and cannot enforce attachment exclusion for {raw_key!r}"
                )


def _validate_preset_projection_mapping(raw: Any, label: str) -> dict[str, str]:
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f"{label} must be a non-empty mapping")
    validated: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"Invalid {label} key: {key!r}")
        if not isinstance(value, str) or value not in PROJECTION_MODES:
            raise ValueError(
                f"Invalid projection mode for {label}[{key!r}]: {value!r} (expected one of {sorted(PROJECTION_MODES)})"
            )
        validated[key] = value
    return validated


def _catalog_preset_projections(config_or_run: dict[str, Any]) -> dict[str, str]:
    workflow_meta = config_or_run.get("workflow")
    if isinstance(workflow_meta, dict):
        if all(isinstance(workflow_meta.get(k), str) and workflow_meta.get(k) for k in ("id", "version", "digest")):
            found = workflow_definitions.preset_leaf_projections_for_root(
                workflow_meta,
            )
            return dict(found) if found is not None else {}
        raw_preset = workflow_meta.get("preset")
        found = (
            workflow_definitions.preset_leaf_projections_for_preset(raw_preset)
            if isinstance(raw_preset, str)
            else None
        )
        return dict(found) if found is not None else {}
    if isinstance(workflow_meta, str):
        found = workflow_definitions.preset_leaf_projections_for_preset(workflow_meta)
        return dict(found) if found is not None else {}
    return {}


def preset_projection_map(config_or_run: dict[str, Any]) -> dict[str, str]:
    """Return preset-locked leaf projections from frozen admission metadata or exact preset catalog."""
    admission = config_or_run.get("admission")
    if isinstance(admission, dict):
        if "preset_leaf_projections" not in admission:
            return {}
        return _validate_preset_projection_mapping(
            admission["preset_leaf_projections"], "admission.preset_leaf_projections",
        )
    return _catalog_preset_projections(config_or_run)


def preset_projection_mode(
    config_or_run: dict[str, Any],
    leaf_path: str,
    leaf: dict[str, Any] | None = None,
) -> str | None:
    """Resolve a preset-locked projection mode for one leaf, if any."""
    preset_map = preset_projection_map(config_or_run)
    if not preset_map:
        return None
    if leaf_path in preset_map:
        return preset_map[leaf_path]
    raw_short = leaf.get("short_path") if isinstance(leaf, dict) else None
    short = raw_short if isinstance(raw_short, str) else leaf_path.removeprefix("root/")
    return preset_map.get(short) if short != leaf_path else None


def _merge_preset_and_explicit_mode(
    leaf_path: str,
    preset_mode: str | None,
    explicit_mode: str | None,
) -> str | None:
    if preset_mode is None:
        return explicit_mode
    if explicit_mode is None:
        return preset_mode
    if explicit_mode not in _PRESET_ALLOWED_OVERRIDES[preset_mode]:
        raise ValueError(
            f"Cannot weaken preset-locked leaf projection for {leaf_path} from {preset_mode!r} to {explicit_mode!r}"
        )
    return explicit_mode


def _scope_targets_blind_leaf(rule: dict[str, Any], identities: set[str]) -> bool:
    audience = rule.get("audience")
    if isinstance(audience, str):
        return audience in identities
    if isinstance(audience, list):
        return any(isinstance(item, str) and item in identities for item in audience)
    return False


def _validate_preset_narrative_blind_leaf(
    config: dict[str, Any],
    extra: dict[str, Any],
    leaf: dict[str, Any],
    *,
    locked_mode: str,
    effective_mode: str,
    unique_role: bool = False,
) -> None:
    path = leaf["path"]
    required_leaf_mode = "task-mcp" if effective_mode == PROJECTION_FACT_RICH_NARRATIVE_BLIND else "text-only"
    overrides = (config.get("routing") or {}).get("node_overrides")
    if isinstance(overrides, dict) and isinstance(overrides.get(path), dict):
        override_mode = overrides[path].get("mode")
        if override_mode is not None and override_mode != required_leaf_mode:
            label = "blind" if effective_mode == PROJECTION_BLIND_PROBLEM_BRIEF else "fact-rich blind"
            raise ValueError(
                f"Cannot grant mode {override_mode!r} to preset-locked {label} leaf {path}; "
                f"only {required_leaf_mode!r} is permitted"
            )
    if locked_mode == PROJECTION_BLIND_PROBLEM_BRIEF:
        if graph_contracts.blind_permissions_forbidden(leaf.get("permissions", {})):
            raise ValueError(f"Preset-locked blind leaf {path} cannot declare workspace, write, shell, or network permissions")
    elif graph_contracts.fact_rich_blind_permissions_forbidden(leaf.get("permissions", {})):
        raise ValueError(
            f"Preset-locked fact-rich blind leaf {path} requires read-only 'workspace' permission and cannot declare "
            "write, shell, or network permissions"
        )
    scopes = extra.get("attachment_scopes")
    if isinstance(scopes, dict):
        raw_short = leaf.get("short_path")
        short = raw_short if isinstance(raw_short, str) and raw_short else path.removeprefix("root/")
        identities = {path, short, locked_mode, effective_mode}
        if unique_role and isinstance(leaf.get("role"), str):
            identities.add(leaf["role"])
        for raw_key, rule in scopes.items():
            if isinstance(rule, dict) and _scope_targets_blind_leaf(rule, identities):
                raise ValueError(f"Cannot grant attachment scope {raw_key!r} to preset-locked blind leaf {path}")


def _validate_preset_locked_projections(
    run: dict[str, Any],
    leaves: list[dict[str, Any]],
    extra: dict[str, Any],
) -> None:
    preset_map = preset_projection_map(run)
    if not preset_map:
        return
    by_path = {leaf["path"]: leaf for leaf in leaves}
    raw_cfg = run.get("config")
    config: dict[str, Any] = raw_cfg if isinstance(raw_cfg, dict) else {}
    for path, locked_mode in preset_map.items():
        leaf = by_path.get(path)
        if leaf is None:
            raise ValueError(f"Preset leaf_projections targets unknown leaf: {path!r}")
        if locked_mode in _BLIND_PROJECTION_MODES:
            explicit = declared_projection_mode(run, path, leaf)
            effective_mode = _merge_preset_and_explicit_mode(path, locked_mode, explicit) or locked_mode
            role = leaf.get("role")
            unique_role = isinstance(role, str) and not any(
                other.get("role") == role and preset_map.get(other["path"]) not in _BLIND_PROJECTION_MODES
                for other in leaves
            )
            _validate_preset_narrative_blind_leaf(
                config,
                extra,
                leaf,
                locked_mode=locked_mode,
                effective_mode=effective_mode,
                unique_role=unique_role,
            )


def verify_preset_projection_binding(
    run: dict[str, Any],
    manifest_root: dict[str, Any] | None,
) -> None:
    """Fail closed if projection policy or admission.preset_leaf_projections diverges from the frozen root."""
    admission = run.get("admission")
    has_recorded = isinstance(admission, dict) and "preset_leaf_projections" in admission
    expected = (
        workflow_definitions.preset_leaf_projections_for_root(manifest_root, leaves=run.get("leaves"))
        if isinstance(manifest_root, dict)
        else None
    )
    require_projection_policy(run)
    if expected is None:
        if has_recorded:
            raise ValueError(
                "Autopilot run admission.preset_leaf_projections is not permitted for a non-preset-locked workflow root"
            )
        return
    if not has_recorded or not isinstance(admission, dict):
        raise ValueError("Autopilot run admission.preset_leaf_projections differs from the frozen preset workflow root")
    recorded = _validate_preset_projection_mapping(
        admission["preset_leaf_projections"], "admission.preset_leaf_projections",
    )
    if recorded != expected:
        raise ValueError("Autopilot run admission.preset_leaf_projections differs from the frozen preset workflow root")


def _validate_declared_leaf_projection_keys(
    extra: dict[str, Any],
    leaves: list[dict[str, Any]],
) -> None:
    if "leaf_projections" not in extra or extra["leaf_projections"] is None:
        return
    raw_map = extra["leaf_projections"]
    if not isinstance(raw_map, dict):
        raise ValueError("inputs.extra.leaf_projections must be a mapping")
    eligible_keys, capability_keys = _leaf_identity_keys(leaves)
    for key, value in raw_map.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"Invalid leaf_projections key: {key!r}")
        _extract_projection_mode_value(value, key)
        if key in capability_keys:
            raise ValueError(f"leaf_projections cannot target capability leaf: {key!r}")
        if key not in eligible_keys:
            raise ValueError(f"leaf_projections targets unknown leaf: {key!r}")


def validate_run_projections(run: dict[str, Any]) -> dict[str, str]:
    """Eagerly validate declared leaf_projections, attachment policies, and per-leaf floors at run admission."""
    extra = _extract_policy_extra(run)
    _validate_attachment_policy(extra)
    leaves = [leaf for leaf in run.get("leaves", ()) if isinstance(leaf, dict) and isinstance(leaf.get("path"), str)]
    _validate_declared_leaf_projection_keys(extra, leaves)
    _validate_preset_locked_projections(run, leaves, extra)
    resolved = {leaf["path"]: resolve_leaf_projection(run, leaf) for leaf in leaves}
    loop_cfg = (run.get("config") or {}).get("loop", {})
    if isinstance(loop_cfg, dict) and "benchmark" in loop_cfg:
        for path, proj in resolved.items():
            if proj.mode in (PROJECTION_BLIND_PROBLEM_BRIEF, PROJECTION_FACT_RICH_NARRATIVE_BLIND, PROJECTION_REVIEWER_FACTUAL):
                raise ValueError(f"Projection mode {proj.mode!r} is incompatible with benchmark loop leaf {path}")
    _validate_live_workspace_exclusions(run, leaves, extra, resolved)
    return {path: proj.mode for path, proj in resolved.items()}


def _workflow_context_resource_candidates(resource: dict[str, Any]) -> list[str]:
    candidates: list[str] = []
    for key in ("path", "id"):
        val = resource.get(key)
        if isinstance(val, str) and val:
            candidates.append(val)
    raw_ids = resource.get("ids")
    if isinstance(raw_ids, list):
        candidates.extend(item for item in raw_ids if isinstance(item, str) and item)
    for src in resource.get("sources") or ():
        if not isinstance(src, dict):
            continue
        for key in ("path", "uri", "resource_id"):
            val = src.get(key)
            if isinstance(val, str) and val:
                candidates.append(val)
    return list(dict.fromkeys(candidates))


def _check_leaf_context_resources(
    run: dict[str, Any],
    leaf: dict[str, Any],
    inst: dict[str, Any],
    projection: LeafProjection,
) -> None:
    for resource in inst.get("resources") or ():
        if not isinstance(resource, dict) or resource.get("kind") != "context":
            continue
        if projection.mode in _BLIND_PROJECTION_MODES:
            res_id = resource.get("ids") or resource.get("id") or "context"
            raise ValueError(
                f"Blind projection leaf {leaf['path']} cannot inherit workflow context resource {res_id!r}"
            )
        for candidate in _workflow_context_resource_candidates(resource):
            if not attachment_visible_for_leaf(run, leaf, candidate, projection=projection):
                raise ValueError(
                    f"Workflow context resource {candidate!r} is excluded for leaf {leaf['path']}"
                )


def validate_workflow_context_resources(
    run: dict[str, Any],
    composition: dict[str, Any] | None,
) -> None:
    """Reject workflow kind='context' resources that violate blind mode or explicit attachment exclusions."""
    if composition is None:
        return
    instances = {
        item["path"]: item
        for item in composition.get("instances", ())
        if isinstance(item, dict) and isinstance(item.get("path"), str)
    }
    for leaf in run.get("leaves", ()):
        if not isinstance(leaf, dict) or not isinstance(leaf.get("path"), str):
            continue
        projection = effective_run_projection(run, leaf)
        if projection.mode not in _BLIND_PROJECTION_MODES and not has_attachment_exclusions(run, projection):
            continue
        inst = instances.get(leaf["path"])
        if isinstance(inst, dict):
            _check_leaf_context_resources(run, leaf, inst, projection)


def validate_manifest_projections(
    run: dict[str, Any],
    composition: dict[str, Any] | None,
    manifest_root: dict[str, Any] | None = None,
) -> None:
    """Validate preset projection binding, run-level projection rules, and workflow context resources together."""
    verify_preset_projection_binding(run, manifest_root)
    validate_run_projections(run)
    validate_workflow_context_resources(run, composition)


def effective_run_projection(run: dict[str, Any], leaf: dict[str, Any]) -> LeafProjection:
    require_projection_policy(run)
    return resolve_leaf_projection(run, leaf)


def visible_source_excerpts(run: dict, leaf: dict, projection: LeafProjection) -> list[dict]:
    if projection.strip_source_excerpts:
        return []
    return [item for item in run["initial_context"].get("source_excerpts", ())
            if attachment_visible_for_leaf(run, leaf, item["path"], projection=projection)]


def report_inline_sources(run: dict, leaf: dict, *, inline_evidence: bool) -> list[dict]:
    """Identify the text delivered by the host, excluding MCP resources and undisclosed file tails."""
    projection = effective_run_projection(run, leaf)
    if projection.mode in _BLIND_PROJECTION_MODES:
        return []
    context = run["initial_context"]
    entries = [context["task_file"]] if context.get("task_file") else []
    if not projection.strip_context_files:
        entries.extend(item for item in context["context_files"] if "handle" not in item)
    if inline_evidence and not projection.strip_operator_evidence:
        entries.extend(context.get("evidence_files", ()))
    records = [{"aliases": aliases, "sha256": sha256_bytes(context[key].encode())}
               for key, aliases in (("goal", ["goal"]), ("task_text", ["task", "task_text"])) if context.get(key)]
    for item in entries:
        if attachment_entry_visible_for_leaf(run, leaf, item, projection=projection):
            name = item.get("source") or item["name"]
            records.append({"aliases": [name], "sha256": sha256_bytes(item["text"].encode())})
    for item in visible_source_excerpts(run, leaf, projection):
        path = item["path"]
        lines = f"L{item['start_line']}-L{item['end_line']}"
        aliases = [f"{path} {lines}", f"{path}#{lines}", f"{item['source_commit']}:{path}#{lines}"]
        records.append({"aliases": aliases, "sha256": sha256_bytes(item["text"].encode())})
    return records


def report_projection(leaf: dict, receipt: dict) -> dict:
    return evidence_report.provenance(receipt) if evidence_report.is_evidence_report_leaf(leaf) else {}


def opening_council_critic(run: dict, leaf: dict) -> bool:
    """Independent opening critics retain factual evidence and repository access."""
    permissions = leaf.get("permissions") or {}
    council = (run.get("admission") or {}).get("council_round")
    return (isinstance(council, dict) and council.get("workflow") == (run.get("workflow") or {}).get("id")
            and preset_projection_mode(run, leaf["path"], leaf) == PROJECTION_REVIEWER_FACTUAL
            and not leaf.get("depends_on") and "capability" not in leaf
            and not evidence_report.is_evidence_report_leaf(leaf)
            and leaf.get("role") == "inspector" and not any(permissions.get(k) for k in ("shell", "write", "network")))


def mode_b_actor(run: dict, leaf: dict, projection: LeafProjection | None = None) -> bool:
    """Only the admitted workspace actor may receive private, backend-specific history."""
    active = projection or effective_run_projection(run, leaf)
    return (not active.strip_upstream_narrative
            and not evidence_report.is_evidence_report_leaf(leaf)
            and leaf.get("role") != "reviewer"
            and leaf.get("review_requirement") != "required"
            and leaf.get("permissions", {}).get("shell") is True
            and ws_identity.workspace_authorized(run["config"], leaf))


def is_blind_proposer_leaf(
    config_or_run: dict[str, Any],
    leaf_path: str,
    *,
    run: dict[str, Any] | None = None,
) -> bool:
    """Return True when the host locks this leaf to the tool-less blind Problem Brief projection."""
    source = run if run is not None else config_or_run
    preset_mode = preset_projection_mode(source, leaf_path)
    explicit_mode = declared_projection_mode(source, leaf_path)
    return _merge_preset_and_explicit_mode(leaf_path, preset_mode, explicit_mode) == PROJECTION_BLIND_PROBLEM_BRIEF


def is_fact_rich_narrative_blind_leaf(
    config_or_run: dict[str, Any],
    leaf_path: str,
    *,
    run: dict[str, Any] | None = None,
) -> bool:
    """Return True when this leaf explicitly opts into the read-only fact_rich_narrative_blind projection."""
    source = run if run is not None else config_or_run
    preset_mode = preset_projection_mode(source, leaf_path)
    explicit_mode = declared_projection_mode(source, leaf_path)
    return _merge_preset_and_explicit_mode(leaf_path, preset_mode, explicit_mode) == PROJECTION_FACT_RICH_NARRATIVE_BLIND


def is_narrative_blind_leaf(
    config_or_run: dict[str, Any],
    leaf_path: str,
    *,
    run: dict[str, Any] | None = None,
) -> bool:
    """Return True for either strict blind_problem_brief or opt-in fact_rich_narrative_blind."""
    source = run if run is not None else config_or_run
    preset_mode = preset_projection_mode(source, leaf_path)
    explicit_mode = declared_projection_mode(source, leaf_path)
    return _merge_preset_and_explicit_mode(leaf_path, preset_mode, explicit_mode) in _BLIND_PROJECTION_MODES


def _is_workspace_mode_leaf(run: dict[str, Any], path: str) -> bool:
    raw_config = run.get("config")
    config = raw_config if isinstance(raw_config, dict) else {}
    routing = config.get("routing")
    overrides = routing.get("node_overrides") if isinstance(routing, dict) else None
    override = overrides.get(path) if isinstance(overrides, dict) else None
    if isinstance(override, dict) and isinstance(override.get("mode"), str):
        return override["mode"] == "workspace-task-mcp"
    if config.get("mode") == "workspace-task-mcp":
        return True
    admission = run.get("admission")
    routes = admission.get("routes") if isinstance(admission, dict) else None
    return isinstance(routes, list) and any(
        isinstance(row, dict) and row.get("path") == path and row.get("mode") == "workspace-task-mcp"
        for row in routes
    )


def is_workspace_producer_leaf(
    run: dict[str, Any],
    leaf: dict[str, Any] | None,
    nstate: dict[str, Any] | None = None,
) -> bool:
    """Return True when a leaf is workspace-authorized, ran in workspace-task-mcp mode, or saved workspace capture."""
    raw_config = run.get("config")
    config: dict[str, Any] = raw_config if isinstance(raw_config, dict) else {}
    if isinstance(leaf, dict):
        if ws_identity.workspace_authorized(config, leaf):
            return True
        path = leaf.get("path")
        if isinstance(path, str) and ws_identity.is_workspace_leaf(leaf) and _is_workspace_mode_leaf(run, path):
            return True
    return isinstance(nstate, dict) and (
        isinstance(nstate.get("workspace_artifact"), dict) or isinstance(nstate.get("workspace_receipt"), dict)
    )


def _has_workspace_upstream(run: dict[str, Any], leaf: dict[str, Any]) -> bool:
    by_path = {item["path"]: item for item in run.get("leaves", ()) if isinstance(item, dict) and "path" in item}
    raw_states = run.get("node_states")
    node_states: dict[str, Any] = raw_states if isinstance(raw_states, dict) else {}
    pending = list(leaf.get("leaf_depends_on", leaf.get("depends_on", ())))
    seen: set[str] = set()
    while pending:
        dep = pending.pop()
        if dep in seen:
            continue
        seen.add(dep)
        producer = by_path.get(dep)
        nstate = node_states.get(dep)
        if is_workspace_producer_leaf(run, producer, nstate if isinstance(nstate, dict) else None):
            return True
        if producer is not None:
            pending.extend(producer.get("leaf_depends_on", producer.get("depends_on", ())))
    return False


def is_reviewer_only_workflow(run: dict[str, Any]) -> bool:
    agent_leaves = [
        item for item in run.get("leaves", ())
        if isinstance(item, dict) and "capability" not in item
    ]
    return bool(agent_leaves) and all(item.get("role") == "reviewer" for item in agent_leaves)


def _is_locked_reviewer_leaf(run: dict[str, Any], leaf: dict[str, Any], declared: str | None) -> bool:
    if opening_council_critic(run, leaf) or declared in (
        PROJECTION_REVIEWER_FACTUAL, PROJECTION_BLIND_PROBLEM_BRIEF, PROJECTION_FACT_RICH_NARRATIVE_BLIND,
    ):
        return True
    if leaf.get("role") != "reviewer" and leaf.get("review_requirement") != "required":
        return False
    loop_cfg = (run.get("config") or {}).get("loop", {})
    if isinstance(loop_cfg, dict) and "benchmark" in loop_cfg:
        return False
    coverage_kind = _rounds.admission_coverage(run).get("kind")
    extra = _extract_extra(run)
    return (
        coverage_kind in ("workspace-loop", "review-leaves", "optimization-loop")
        or _has_workspace_upstream(run, leaf)
        or (is_reviewer_only_workflow(run) and not leaf.get("depends_on"))
        or bool(_FACTUAL_EXTRA_KEYS.intersection(extra))
    )


def _check_projection_compatibility(
    run: dict[str, Any],
    leaf: dict[str, Any],
    projection: LeafProjection,
) -> None:
    coverage_kind = _rounds.admission_coverage(run).get("kind")
    if opening_council_critic(run, leaf) and projection.mode != PROJECTION_REVIEWER_FACTUAL:
        raise ValueError("Council critics require the same factual projection with repository and evidence access")
    if (projection.mode in (PROJECTION_REVIEWER_FACTUAL, PROJECTION_BLIND_PROBLEM_BRIEF, PROJECTION_FACT_RICH_NARRATIVE_BLIND)
            and (leaf.get("permissions") or {}).get("network")):
        raise ValueError(f"Projection {projection.mode} at {leaf['path']} must stay offline")
    if projection.mode == PROJECTION_FACT_RICH_NARRATIVE_BLIND:
        perms = leaf.get("permissions") or {}
        if perms.get("write") or perms.get("shell"):
            raise ValueError(f"Projection {projection.mode} at {leaf['path']} must be read-only (write=[], shell=False)")
        if not isinstance(perms.get("read"), list) or "workspace" not in perms["read"]:
            raise ValueError(
                f"Projection {projection.mode} at {leaf['path']} requires read-only 'workspace' permission "
                "for its pinned repository view"
            )
        overrides = ((run.get("config") or {}).get("routing") or {}).get("node_overrides")
        if isinstance(overrides, dict) and isinstance(overrides.get(leaf["path"]), dict):
            override_mode = overrides[leaf["path"]].get("mode")
            if override_mode is not None and override_mode != "task-mcp":
                raise ValueError(
                    f"Projection {projection.mode} at {leaf['path']} requires 'task-mcp' mode, got {override_mode!r}"
                )
        if isinstance(run.get("initial_context"), dict):
            if admitted_problem_brief(run) is None:
                raise ValueError(
                    f"Projection {projection.mode} at {leaf['path']} requires an authenticated admitted problem_brief"
                )
        else:
            supplied_brief = ((run.get("config") or {}).get("inputs") or {}).get("problem_brief")
            if not isinstance(supplied_brief, dict) or not supplied_brief:
                raise ValueError(
                    f"Projection {projection.mode} at {leaf['path']} requires an explicit admitted problem_brief"
                )
            digest = (run.get("admission") or {}).get("problem_brief_sha256")
            if digest is not None and canonical_sha256(supplied_brief) != digest:
                raise ValueError("Problem brief differs from admission")
    loop_cfg = (run.get("config") or {}).get("loop", {})
    if projection.mode in _BLIND_PROJECTION_MODES and (
        coverage_kind == "workspace-loop" or _has_workspace_upstream(run, leaf) or is_workspace_producer_leaf(run, leaf)
    ):
        raise ValueError(
            f"Projection mode {projection.mode!r} is incompatible with workspace-loop leaf {leaf['path']}"
        )
    if isinstance(loop_cfg, dict) and "benchmark" in loop_cfg and projection.mode in (
        PROJECTION_BLIND_PROBLEM_BRIEF,
        PROJECTION_FACT_RICH_NARRATIVE_BLIND,
        PROJECTION_REVIEWER_FACTUAL,
    ):
        raise ValueError(
            f"Projection mode {projection.mode!r} is incompatible with benchmark loop leaf {leaf['path']}"
        )


def resolve_leaf_projection(run: dict[str, Any], leaf: dict[str, Any]) -> LeafProjection:
    """Determine the host-enforced input projection policy for one leaf."""
    if "capability" in leaf:
        return _DEFAULT_PROJECTION
    preset_mode = preset_projection_mode(run, leaf["path"], leaf)
    explicit = declared_projection_mode(run, leaf["path"], leaf)
    effective_declared = _merge_preset_and_explicit_mode(leaf["path"], preset_mode, explicit)
    if _is_locked_reviewer_leaf(run, leaf, effective_declared):
        if effective_declared is not None:
            if effective_declared not in (
                PROJECTION_REVIEWER_FACTUAL, PROJECTION_BLIND_PROBLEM_BRIEF, PROJECTION_FACT_RICH_NARRATIVE_BLIND,
            ):
                raise ValueError(
                    f"Cannot downgrade locked reviewer leaf {leaf['path']} to projection {effective_declared!r}"
                )
            projection = _PROJECTION_BY_MODE[effective_declared]
        else:
            projection = _REVIEWER_PROJECTION
    elif effective_declared is not None:
        projection = _PROJECTION_BY_MODE[effective_declared]
    else:
        projection = _DEFAULT_PROJECTION
    _check_projection_compatibility(run, leaf, projection)
    return projection


def has_factual_reviewer_downstream(run: dict[str, Any], producer_leaf: dict[str, Any]) -> bool:
    """Return True when any downstream leaf of producer_leaf runs under reviewer_factual_manifest."""
    producer_path = producer_leaf.get("path")
    if not isinstance(producer_path, str) or not producer_path:
        return False
    leaves = [item for item in run.get("leaves", ()) if isinstance(item, dict) and isinstance(item.get("path"), str)]
    dependents: dict[str, list[dict[str, Any]]] = {}
    for item in leaves:
        for dep in item.get("depends_on", ()):
            if isinstance(dep, str):
                dependents.setdefault(dep, []).append(item)
    seen: set[str] = set()
    pending = list(dependents.get(producer_path, ()))
    while pending:
        current = pending.pop()
        path = current["path"]
        if path in seen:
            continue
        seen.add(path)
        if resolve_leaf_projection(run, current).mode == PROJECTION_REVIEWER_FACTUAL:
            return True
        pending.extend(dependents.get(path, ()))
    return False


def _matches_audience(entry: Any, leaf: dict[str, Any], projection: LeafProjection) -> bool:
    if entry is None:
        return True
    allowed = {entry} if isinstance(entry, str) else set(entry) if isinstance(entry, list) else set()
    identities = {leaf.get("path"), leaf.get("short_path"), leaf.get("role"), projection.mode}
    return bool(allowed & {item for item in identities if isinstance(item, str)})


def has_attachment_exclusions(run: dict[str, Any], projection: LeafProjection) -> bool:
    """Return True when the run declares attachment narrative or audience exclusions for this leaf."""
    if projection.strip_operator_evidence or projection.strip_context_files:
        return True
    extra = _extract_policy_extra(run)
    _validate_attachment_policy(extra)
    if projection.mode == PROJECTION_REVIEWER_FACTUAL and extra.get("author_narrative_attachments"):
        return True
    return bool(extra.get("attachment_scopes"))


def _normalize_match_path(path: str, match_opts: tuple[bool, bool, tuple[str, ...]]) -> str:
    case_insensitive, unicode_norm, ci_dirs = match_opts
    norm = unicodedata.normalize("NFC", path) if (unicode_norm or case_insensitive) else path
    if case_insensitive:
        return norm.casefold()
    nfc_path = norm if unicode_norm else unicodedata.normalize("NFC", path)
    for ci_dir in ci_dirs:
        nfc_ci = unicodedata.normalize("NFC", ci_dir)
        if nfc_path == nfc_ci:
            return nfc_ci
        prefix = nfc_ci + "/"
        if nfc_path.startswith(prefix):
            return prefix + nfc_path[len(prefix):].casefold()
    return norm


def _path_under_ci_dir(path: str, ci_dirs: tuple[str, ...]) -> bool:
    if not ci_dirs:
        return False
    nfc_path = unicodedata.normalize("NFC", path)
    return any(
        nfc_path == (nfc_ci := unicodedata.normalize("NFC", ci_dir)) or nfc_path.startswith(nfc_ci + "/")
        for ci_dir in ci_dirs
    )


def _attachment_pattern_matches(
    canon_pattern: str,
    canon_name: str,
    canon_base: str,
    *,
    ambiguous_dir: bool = False,
    match_opts: tuple[bool, bool, tuple[str, ...]] = (False, False, ()),
) -> bool:
    if not canon_pattern:
        return False
    case_insensitive, unicode_norm, ci_dirs = match_opts
    pat = _normalize_match_path(canon_pattern, match_opts)
    name = _normalize_match_path(canon_name, match_opts)
    base_ci = case_insensitive or _path_under_ci_dir(canon_name, ci_dirs) or _path_under_ci_dir(canon_pattern, ci_dirs)
    base_opts = (base_ci, unicode_norm or base_ci, ())
    base = _normalize_match_path(canon_base, base_opts)
    pat_base = _normalize_match_path(PurePosixPath(canon_pattern).name, base_opts)
    if pat == name or ("/" not in canon_pattern and pat_base == base):
        return True
    return ambiguous_dir and "/" in canon_pattern and pat_base == base


def _matching_scope_rules(
    scopes: dict[Any, Any],
    canon_name: str,
    canon_base: str,
    *,
    ambiguous_dir: bool = False,
    match_opts: tuple[bool, bool, tuple[str, ...]] = (False, False, ()),
) -> list[dict[str, Any]]:
    case_insensitive, unicode_norm, ci_dirs = match_opts
    name = _normalize_match_path(canon_name, match_opts)
    name_in_ci = case_insensitive or _path_under_ci_dir(canon_name, ci_dirs)
    exact: list[dict[str, Any]] = []
    base_matches: list[dict[str, Any]] = []
    ambiguous_matches: list[dict[str, Any]] = []
    for raw_key, rule in scopes.items():
        canon_key = canonical_attachment_path(raw_key, reject_parent=True)
        cmp_key = _normalize_match_path(canon_key, match_opts)
        base_ci = name_in_ci or _path_under_ci_dir(canon_key, ci_dirs)
        base_opts = (base_ci, unicode_norm or base_ci, ())
        cmp_base = _normalize_match_path(canon_base, base_opts)
        key_base = _normalize_match_path(PurePosixPath(canon_key).name, base_opts)
        if cmp_key == name:
            exact.append(rule)
        elif "/" not in canon_key and key_base == cmp_base:
            base_matches.append(rule)
        elif ambiguous_dir and "/" in canon_key and key_base == cmp_base:
            ambiguous_matches.append(rule)
    if exact:
        return [*exact, *ambiguous_matches]
    if base_matches:
        return [*base_matches, *ambiguous_matches]
    return ambiguous_matches


def attachment_visible_for_leaf(
    run: dict[str, Any],
    leaf: dict[str, Any],
    name: str,
    *,
    projection: LeafProjection | None = None,
    ambiguous_dir: bool = False,
) -> bool:
    """Return whether a context, repository, or operator-evidence path may be exposed to this leaf."""
    active = effective_run_projection(run, leaf) if projection is None else projection
    if active.strip_operator_evidence or active.strip_context_files:
        return False
    if not has_attachment_exclusions(run, active):
        return True
    extra = _extract_policy_extra(run)
    _validate_attachment_policy(extra)
    ctx = run.get("initial_context") or {}
    case_insensitive = bool(ctx.get("case_insensitive_fs"))
    unicode_norm = bool(ctx.get("unicode_normalization_insensitive")) or case_insensitive
    raw_ci_dirs = ctx.get("case_insensitive_dirs")
    ci_dirs = tuple(
        d.strip("/") for d in raw_ci_dirs if isinstance(d, str) and d.strip("/")
    ) if isinstance(raw_ci_dirs, list) else ()
    return _attachment_allowed_by_policy(
        extra,
        leaf,
        active,
        name,
        (ambiguous_dir, (case_insensitive, unicode_norm, ci_dirs)),
    )


def attachment_entry_visible_for_leaf(
    run: dict[str, Any],
    leaf: dict[str, Any],
    item: dict[str, Any],
    *,
    projection: LeafProjection | None = None,
) -> bool:
    """Check visibility against transport name, original source paths, and any ambiguous basename-only sources."""
    handoff = (run.get("admission") or {}).get("writer_handoff")
    if handoff and item.get("sha256") == handoff["file_sha256"] and leaf["path"] != handoff["writer"]:
        return False
    candidates: list[str] = []
    for key in ("name", "source"):
        raw = item.get(key)
        if isinstance(raw, str) and raw:
            candidates.append(raw)
    raw_sources = item.get("source_paths")
    if item.get("requires_workspace_read"):
        grants = leaf.get("permissions", {}).get("read", [])
        if (not isinstance(raw_sources, list) or not raw_sources
                or any(not workflow_definitions.scope_covers("workspace/" + src, grants) for src in raw_sources)):
            return False
    if isinstance(raw_sources, list):
        candidates.extend(src for src in raw_sources if isinstance(src, str) and src)
    ambiguous: list[str] = []
    raw_amb = item.get("ambiguous_sources")
    if isinstance(raw_amb, list):
        ambiguous.extend(src for src in raw_amb if isinstance(src, str) and src)
    if not candidates and not ambiguous:
        return attachment_visible_for_leaf(run, leaf, "", projection=projection)
    if not all(attachment_visible_for_leaf(run, leaf, cand, projection=projection) for cand in candidates):
        return False
    return all(
        attachment_visible_for_leaf(run, leaf, cand, projection=projection, ambiguous_dir=True)
        for cand in ambiguous
    )


def check_exposed_paths_for_leaf(
    run: dict[str, Any],
    leaf: dict[str, Any],
    paths: Any,
    *,
    projection: LeafProjection,
    label: str,
) -> None:
    """Fail closed when a sealed repository view or capture exposes an explicitly excluded path."""
    if not has_attachment_exclusions(run, projection):
        return
    for item in paths:
        if isinstance(item, str) and item and not attachment_visible_for_leaf(run, leaf, item, projection=projection):
            raise ValueError(f"{label} exposes excluded attachment {item!r} for leaf {leaf['path']}")


def repo_view_path_visible_for_leaf(
    run: dict[str, Any],
    leaf: dict[str, Any],
    name: str,
    *,
    projection: LeafProjection | None = None,
) -> bool:
    """Check whether a pinned repository view path may be exposed to this leaf."""
    active = effective_run_projection(run, leaf) if projection is None else projection
    if active.strip_repo_view:
        return False
    if active.mode != PROJECTION_FACT_RICH_NARRATIVE_BLIND:
        return attachment_visible_for_leaf(run, leaf, name, projection=active)
    canon = canonical_attachment_path(name)
    if graph_contracts.has_fact_rich_forbidden_repo_part(canon):
        return False
    extra = _extract_policy_extra(run)
    _validate_attachment_policy(extra)
    if not extra.get("author_narrative_attachments") and not extra.get("attachment_scopes"):
        return True
    ctx = run.get("initial_context") or {}
    case_insensitive = bool(ctx.get("case_insensitive_fs"))
    unicode_norm = bool(ctx.get("unicode_normalization_insensitive")) or case_insensitive
    raw_ci_dirs = ctx.get("case_insensitive_dirs")
    ci_dirs = tuple(
        d.strip("/") for d in raw_ci_dirs if isinstance(d, str) and d.strip("/")
    ) if isinstance(raw_ci_dirs, list) else ()
    return _attachment_allowed_by_policy(
        extra, leaf, active, name, (False, (case_insensitive, unicode_norm, ci_dirs)),
    )


def check_exposed_repo_view_paths_for_leaf(
    run: dict[str, Any],
    leaf: dict[str, Any],
    paths: Any,
    *,
    projection: LeafProjection,
    label: str,
) -> None:
    """Fail closed when a pinned repository view exposes forbidden control dirs or excluded attachments."""
    if projection.mode != PROJECTION_FACT_RICH_NARRATIVE_BLIND and not has_attachment_exclusions(run, projection):
        return
    for item in paths:
        if isinstance(item, str) and item and not repo_view_path_visible_for_leaf(run, leaf, item, projection=projection):
            raise ValueError(f"{label} exposes forbidden or excluded path {item!r} for leaf {leaf['path']}")


def _authoritative_clarifications(extra: dict[str, Any]) -> list[dict[str, Any]]:
    raw = extra.get("binding_clarifications")
    if not isinstance(raw, list):
        return []
    accepted: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        source = item.get("source")
        text = item.get("text")
        if not isinstance(source, str) or not isinstance(text, str) or not text.strip():
            continue
        lowered = source.strip().lower()
        if any(
            lowered == prefix or lowered.startswith(tuple(prefix + delim for delim in _CLARIFICATION_DELIMITERS))
            for prefix in _ALLOWED_CLARIFICATION_SOURCES
        ):
            accepted.append({"source": source.strip(), "text": text})
    return accepted


def _workspace_receipt_is_clean(selected: dict[str, Any]) -> bool:
    if "git_status_ok" in selected or "post_acceptance_status_ok" in selected:
        return ws_identity.verified_clean(selected)
    if "working_tree_dirty" in selected:
        return selected.get("working_tree_dirty") is False and not selected.get("git_status_short")
    return False


def _workspace_candidate_digest(selected: dict[str, Any]) -> str | None:
    raw_art = selected.get("artifact_sha256")
    art_sha = raw_art.strip().lower() if isinstance(raw_art, str) and _SHA256_RE.fullmatch(raw_art.strip().lower()) else None
    if not _workspace_receipt_is_clean(selected):
        return f"workspace-capture:{art_sha}" if art_sha else None
    head = selected.get("round_end_head")
    if isinstance(head, str) and (cleaned := head.strip()) and _FULL_COMMIT_RE.fullmatch(cleaned):
        return cleaned.lower()
    return f"workspace-capture:{art_sha}" if art_sha else None


def _normalize_hex_identity(value: Any) -> Any:
    if isinstance(value, str):
        cleaned = value.strip()
        if _FULL_COMMIT_RE.fullmatch(cleaned) or _SHA256_RE.fullmatch(cleaned.lower()):
            return cleaned.lower()
    return value


def _repo_view_summary(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    summary = {
        key: _normalize_hex_identity(raw[key])
        for key in ("commit", "sha256")
        if isinstance(raw.get(key), str) and raw[key]
    }
    return summary or None


def _resolve_candidate_digest(
    run: dict[str, Any],
    workspace_receipts: list[dict[str, Any]],
) -> tuple[str | None, bool]:
    """Resolve ``(candidate_digest, attested)``; only host-attested identities may certify checks."""
    if workspace_receipts:
        digest = _workspace_candidate_digest(workspace_receipts[-1])
        return digest, digest is not None
    ctx = run.get("initial_context") or {}
    repo_view = ctx.get("repo_view")
    if isinstance(repo_view, dict) and isinstance(repo_view.get("commit"), str) and _FULL_COMMIT_RE.fullmatch(repo_view["commit"].strip()):
        return repo_view["commit"].strip().lower(), True
    packet = ctx.get("review_packet")
    if isinstance(packet, dict) and isinstance(packet.get("packet_sha256"), str) and _SHA256_RE.fullmatch(packet["packet_sha256"].strip().lower()):
        return packet["packet_sha256"].strip().lower(), True
    extra = _extract_extra(run)
    subject = extra.get("candidate_subject")
    if isinstance(subject, dict) and isinstance(subject.get("digest"), str):
        cleaned = subject["digest"].strip()
        if _SUBJECT_DIGEST_RE.fullmatch(cleaned):
            return cleaned.lower(), False
    return None, False


def _sanitize_check_id_checked(receipt: dict[str, Any], *, host_verified: bool = False) -> tuple[str, bool]:
    raw = receipt.get("check_id") if (host_verified or "check_id" in receipt) else receipt.get("name")
    if isinstance(raw, str) and (cleaned := raw.strip()) and _CHECK_ID_RE.fullmatch(cleaned):
        return cleaned, False
    return "invalid_check_id", True


def _sanitize_check_status(raw: Any) -> str:
    if isinstance(raw, str) and (cleaned := raw.strip().lower()) in _ALLOWED_CHECK_STATUSES:
        return cleaned
    return "unknown"


def _sanitize_check_source(raw: Any, *, host_verified: bool) -> str:
    if host_verified:
        return "host"
    if isinstance(raw, str) and (cleaned := raw.strip().lower()) in _ALLOWED_CHECK_SOURCES:
        return cleaned
    return "unknown"


def _sanitize_subject_digest(raw: Any) -> tuple[str | None, bool]:
    if not isinstance(raw, str) or not (cleaned := raw.strip()):
        return None, False
    if not _SUBJECT_DIGEST_RE.fullmatch(cleaned):
        return None, True
    return cleaned.lower(), False


def _normalize_host_check_evidence_ref(raw: Any) -> str:
    if not isinstance(raw, str) or not (cleaned := raw.strip()) or len(cleaned) > _MAX_EVIDENCE_REF_LEN or any(
        ch.isspace() for ch in cleaned
    ):
        raise ValueError(f"Invalid host check evidence_ref: {raw!r}")
    canonical = canonical_attachment_path(cleaned, reject_parent=True)
    if not canonical:
        raise ValueError(f"Invalid host check evidence_ref: {raw!r}")
    return canonical


def _writer_scope(receipt: dict) -> tuple[str, str] | None:
    if "writer_leaf" not in receipt and "writer_attempt" not in receipt:
        return None
    leaf, attempt = receipt.get("writer_leaf"), receipt.get("writer_attempt")
    if (not isinstance(leaf, str) or not isinstance(attempt, str)
            or not leaf or not attempt or any(c.isspace() for c in leaf + attempt)):
        raise ValueError("Host check requires both writer_leaf and writer_attempt")
    return leaf, attempt


def _normalize_optional_host_check_fields(receipt: dict[str, Any], normalized: dict[str, Any]) -> None:
    if "round" in receipt:
        rec_round = receipt["round"]
        if type(rec_round) is not int or rec_round < 1:
            raise ValueError(f"Host check round must be a positive integer, got {rec_round!r}")
        normalized["round"] = rec_round
    if "exit_code" in receipt:
        exit_code = receipt["exit_code"]
        if type(exit_code) is not int:
            raise ValueError(f"Host check exit_code must be an integer, got {exit_code!r}")
        normalized["exit_code"] = exit_code
    if (ev := receipt.get("evidence_ref")) is not None:
        normalized["evidence_ref"] = _normalize_host_check_evidence_ref(ev)
    if (diag := receipt.get("diagnostic")) is not None:
        if not isinstance(diag, str):
            raise ValueError("Host check diagnostic must be a string")
        if diag.strip():
            normalized["diagnostic"] = diag[:_MAX_DIAGNOSTIC_LEN]


def normalize_host_check_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a host-recorded fixed-check receipt before durable persistence."""
    if not isinstance(receipt, dict):
        raise ValueError("Host check receipt must be a mapping")
    raw_id = receipt.get("check_id")
    if not isinstance(raw_id, str) or not (check_id := raw_id.strip()) or not _CHECK_ID_RE.fullmatch(check_id):
        raise ValueError(f"Invalid host check_id: {raw_id!r}")
    raw_status = receipt.get("status")
    if not isinstance(raw_status, str) or (status := raw_status.strip().lower()) not in _ALLOWED_CHECK_STATUSES:
        raise ValueError(f"Invalid host check status: {raw_status!r}")
    observed_digest, invalid_digest = _sanitize_subject_digest(receipt.get("subject_digest"))
    if observed_digest is None or invalid_digest:
        raise ValueError(f"Host check receipt requires a valid subject_digest, got {receipt.get('subject_digest')!r}")
    normalized: dict[str, Any] = {"check_id": check_id, "status": status, "subject_digest": observed_digest}
    if scope := _writer_scope(receipt):
        normalized["writer_leaf"], normalized["writer_attempt"] = scope
    if "product_inventory_sha256" in receipt:
        inventory = receipt["product_inventory_sha256"]
        if not isinstance(inventory, str) or not _SHA256_RE.fullmatch(inventory):
            raise ValueError("Invalid host check product inventory SHA-256")
        normalized["product_inventory_sha256"] = inventory
    if check_id == _counterfactual.CHECK:
        normalized.update({k: receipt[k] for k in _counterfactual.IDENTITY if k in receipt})
    _normalize_optional_host_check_fields(receipt, normalized)
    if normalized["status"] == "passed" and "exit_code" in normalized and normalized["exit_code"] != 0:
        raise ValueError(
            f"Host check receipt cannot record status='passed' with nonzero exit_code={normalized['exit_code']}"
        )
    return normalized


def _safe_evidence_ref(
    run: dict[str, Any],
    leaf: dict[str, Any],
    projection: LeafProjection,
    raw: Any,
) -> str | None:
    if raw is None:
        return None
    try:
        canonical = _normalize_host_check_evidence_ref(raw)
        if not attachment_visible_for_leaf(run, leaf, canonical, projection=projection):
            return None
    except ValueError:
        return None
    return canonical


def _stale_check_entry(
    check_id: str,
    reason: str,
    expected_digest: str | None,
    observed_digest: str | None,
    rec_round: int | None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "check_id": check_id,
        "status": "stale_rejected",
        "authority_effect": "none",
        "certifies_candidate": False,
        "reason": reason,
        "expected_subject_digest": expected_digest,
        "observed_subject_digest": observed_digest,
    }
    if rec_round is not None:
        entry["round"] = rec_round
    return entry


def _host_check_invalid_reason(
    invalid_check_id: bool,
    status: str,
    raw_exit: Any,
    rec_round: int | None,
    dispatch_round: int | None,
) -> str | None:
    if invalid_check_id:
        return "invalid_check_id"
    if dispatch_round is not None:
        if rec_round is None:
            return "missing_round_binding"
        if rec_round != dispatch_round:
            return "prior_round_receipt"
    if raw_exit is not _UNSET and type(raw_exit) is not int:
        return "invalid_exit_code"
    if status == "passed" and type(raw_exit) is int and raw_exit != 0:
        return "contradictory_exit_code"
    return None


def _stale_check_reason(
    host_info: tuple[bool, bool, str, Any, int | None, int | None],
    digests: tuple[str | None, str | None, bool],
) -> str | None:
    host_verified, invalid_check_id, status, raw_exit, rec_round, dispatch_round = host_info
    candidate_digest, observed_digest, invalid_digest = digests
    if host_verified and (
        host_reason := _host_check_invalid_reason(invalid_check_id, status, raw_exit, rec_round, dispatch_round)
    ) is not None:
        return host_reason
    if candidate_digest is None:
        return "missing_candidate_digest"
    if observed_digest is None:
        return "invalid_subject_digest" if invalid_digest else "missing_subject_digest"
    return "subject_digest_mismatch" if observed_digest != candidate_digest else None


def _project_check_receipt(
    receipt: dict[str, Any],
    candidate: tuple[str | None, bool],
    *,
    flags: tuple[bool, bool, int | None],
    visibility: tuple[dict[str, Any], dict[str, Any], LeafProjection],
) -> dict[str, Any]:
    run, leaf, projection = visibility
    candidate_digest, candidate_attested = candidate
    host_verified, superseded, dispatch_round = flags
    check_id, invalid_check_id = _sanitize_check_id_checked(receipt, host_verified=host_verified)
    status = _sanitize_check_status(receipt.get("status"))
    observed_digest, invalid_digest = _sanitize_subject_digest(receipt.get("subject_digest"))
    raw_round = receipt.get("round")
    rec_round = raw_round if type(raw_round) is int else None
    raw_exit = receipt.get("exit_code", _UNSET)
    if (
        reason := _stale_check_reason(
            (host_verified, invalid_check_id, status, raw_exit, rec_round, dispatch_round),
            (candidate_digest, observed_digest, invalid_digest),
        )
    ) is not None:
        return _stale_check_entry(check_id, reason, candidate_digest, observed_digest, rec_round)
    source = _sanitize_check_source(receipt.get("source"), host_verified=host_verified)
    certifies = host_verified and candidate_attested and not superseded and status == "passed"
    if check_id == _counterfactual.CHECK:
        certifies = (certifies and all(k in receipt for k in _counterfactual.IDENTITY)
                     and receipt.get("run_id") == run.get("run_id")
                     and receipt.get("product_inventory_sha256") == receipt.get("writer_product_inventory_sha256")
                     == canonical_sha256(receipt.get("winner_product_inventory")))
    projected: dict[str, Any] = {
        "check_id": check_id,
        "status": status,
        "source": source,
        "provenance": "host_verified" if host_verified else "unverified_input",
        "subject_digest": observed_digest,
        "authority_effect": "verified_host_check" if certifies else "none",
        "certifies_candidate": certifies,
    }
    if rec_round is not None:
        projected["round"] = rec_round
    if superseded:
        projected["superseded"] = True
    elif host_verified and status == "passed" and not candidate_attested:
        projected["reason"] = "unattested_candidate_digest"
    if type(raw_exit) is int:
        projected["exit_code"] = raw_exit
    if (ev_ref := _safe_evidence_ref(run, leaf, projection, receipt.get("evidence_ref"))) is not None:
        projected["evidence_ref"] = ev_ref
    if host_verified:
        projected.update({k: receipt[k] for k in ("writer_leaf", "writer_attempt", "product_inventory_sha256") if k in receipt})
        if check_id == _counterfactual.CHECK:
            projected.update({k: receipt[k] for k in _counterfactual.IDENTITY if k in receipt})
    if host_verified and isinstance(receipt.get("diagnostic"), str) and receipt["diagnostic"].strip():
        projected["diagnostic"] = receipt["diagnostic"]
    return projected


def _project_host_checks(
    visibility: tuple[dict[str, Any], dict[str, Any], LeafProjection],
    candidate: tuple[str | None, bool],
    *,
    host_check_receipts: list[dict[str, Any]],
    dispatch_round: int,
    workspace: dict,
) -> list[dict[str, Any]]:
    projected: list[dict[str, Any]] = []
    writer = (workspace.get("instance"), workspace.get("agent_run_id"))
    _, leaf, _ = visibility
    required = leaf.get("required_host_check")
    if isinstance(host_check_receipts, list):
        seen: set[tuple[str, str, tuple[str, str] | None]] = set()
        for item in reversed(host_check_receipts):
            if not isinstance(item, dict):
                continue
            cid, invalid_id = _sanitize_check_id_checked(item, host_verified=True)
            scope = _writer_scope(item)
            if scope is not None and scope != writer:
                continue
            obs_digest, invalid_digest = _sanitize_subject_digest(item.get("subject_digest"))
            raw_round = item.get("round")
            rec_round = raw_round if type(raw_round) is int else None
            if scope is None and cid == required:
                projected.append(_stale_check_entry(cid, "missing_writer_scope", candidate[0], obs_digest, rec_round))
                continue
            superseded = False
            if rec_round == dispatch_round and not invalid_id and obs_digest is not None and not invalid_digest:
                key = (cid, obs_digest, scope)
                superseded = key in seen
                seen.add(key)
            projected.append(_project_check_receipt(
                item, candidate, flags=(True, superseded, dispatch_round), visibility=visibility,
            ))
        projected.reverse()
    return projected


def _strip_keys(value: Any, forbidden: frozenset[str]) -> Any:
    if isinstance(value, dict):
        return {k: _strip_keys(v, forbidden) for k, v in value.items() if k not in forbidden}
    if isinstance(value, list):
        return [_strip_keys(item, forbidden) for item in value]
    return value


def _strip_reviewer_nested_keys(value: Any) -> Any:
    return _strip_keys(value, _REVIEWER_FORBIDDEN_NESTED_KEYS)


def _build_contract_section(
    run: dict[str, Any],
    leaf: dict[str, Any],
    extra: dict[str, Any],
    projection: LeafProjection,
) -> dict[str, Any]:
    ctx = run.get("initial_context") or {}
    contract: dict[str, Any] = {}
    if ctx.get("goal"):
        contract["goal"] = ctx["goal"]
    task_file = ctx.get("task_file")
    if (
        isinstance(task_file, dict)
        and isinstance(task_file.get("source"), str)
        and attachment_entry_visible_for_leaf(run, leaf, task_file, projection=projection)
    ):
        contract["task_ref"] = task_file["source"]
    for key in ("acceptance_ref", "scope", "hard_constraints"):
        if key in extra and extra[key] is not None:
            contract[key] = _strip_reviewer_nested_keys(extra[key])
    if brief := admitted_problem_brief(run):
        contract["problem_brief"] = brief
    clarifications = _authoritative_clarifications(extra)
    if clarifications:
        contract["binding_clarifications"] = clarifications
    return contract


def trial_ledger_lines(run: dict, leaf: dict, number: int, *, attempt_id: str | None = None) -> list[str]:
    contract = _build_contract_section(run, leaf, _extract_extra(run), effective_run_projection(run, leaf))
    ledger = _rounds.experiment_ledger(run, number, contract, attempt_id=attempt_id)
    return ["", "Experiment Ledger (host-settled):", json.dumps(ledger, sort_keys=True, ensure_ascii=False, separators=(",", ":"))]


def _build_subject_section(
    run: dict[str, Any],
    extra: dict[str, Any],
    workspace_receipts: list[dict[str, Any]],
) -> tuple[dict[str, Any], tuple[str | None, bool]]:
    ctx = run.get("initial_context") or {}
    candidate = _resolve_candidate_digest(run, workspace_receipts)
    subject: dict[str, Any] = {"candidate_digest": candidate[0]} if candidate[0] is not None else {}
    baseline_rv = _repo_view_summary(ctx.get("repo_view"))
    candidate_rv = _repo_view_summary(workspace_receipts[-1].get("workspace_repo_view")) if workspace_receipts else baseline_rv
    if candidate_rv is not None:
        subject["repo_view"] = candidate_rv
    if baseline_rv is not None and baseline_rv != candidate_rv:
        subject["baseline_repo_view"] = baseline_rv
    if workspace_receipts:
        hex_keys = frozenset({"round_end_head", "round_start_head", "artifact_sha256"})
        subject["workspace_captures"] = [
            {
                key: (_normalize_hex_identity(rec[key]) if key in hex_keys else rec[key])
                for key in ("instance", "round_end_head", "round_start_head", "working_tree_dirty",
                            "artifact_uri", "artifact_sha256") if key in rec
            }
            for rec in workspace_receipts
        ]
    if isinstance(extra.get("candidate_subject"), dict):
        cand_ref = _strip_reviewer_nested_keys(extra["candidate_subject"])
        if isinstance(cand_ref, dict) and "digest" in cand_ref:
            raw_cand = cand_ref.get("digest")
            cleaned_cand = raw_cand.strip() if isinstance(raw_cand, str) else ""
            if _SUBJECT_DIGEST_RE.fullmatch(cleaned_cand):
                cand_ref["digest"] = cleaned_cand.lower()
            else:
                cand_ref.pop("digest", None)
        subject["candidate_ref"] = cand_ref
    if "incumbent" in extra and extra["incumbent"] is not None:
        subject["incumbent"] = _strip_reviewer_nested_keys(extra["incumbent"])
    if (
        isinstance(extra.get("incumbent_digest"), str)
        and (cleaned_inc := extra["incumbent_digest"].strip())
        and _SUBJECT_DIGEST_RE.fullmatch(cleaned_inc)
    ):
        subject["incumbent_digest"] = cleaned_inc.lower()
    return subject, candidate


def reviewer_packet_facts(run: dict, leaf: dict, workspace_receipts: list[dict]) -> dict:
    packet = (run.get("initial_context") or {}).get("review_packet") or {}
    if workspace_receipts:
        candidate = _workspace_candidate_digest(workspace_receipts[-1])
        if not candidate or candidate != packet.get("repository", {}).get("head"):
            return {}
    if not packet or has_attachment_exclusions(run, effective_run_projection(run, leaf)):
        return {}
    return {key: packet[key] for key in ("test_hygiene", "commits_last_30_days") if packet.get(key)}


def reviewer_preflight(run: dict, leaf: dict, workspace_receipts: list[dict]) -> dict | None:
    ctx = run.get("initial_context") or {}
    bundle = ctx.get("preflight")
    pin = run.get("admission", {}).get("preflight_sha256")
    if bundle is None and pin is None:
        return None
    if not isinstance(bundle, dict) or not pin or bundle.get("bundle_sha256") != pin:
        raise ValueError("Review preflight differs from admission")
    packet = ctx["review_packet"]
    subject, _ = _resolve_candidate_digest(run, workspace_receipts)
    expected = preflight.binding(packet, subject or "", ctx["extra"].get("review_scope", "static-only"))
    preflight.verify(bundle, expected)
    if has_attachment_exclusions(run, effective_run_projection(run, leaf)):
        return {"authority_effect": "none", "unavailable": "attachment exclusions"}
    return bundle


def _reviewer_measurement(run: dict, workspace: dict, dispatch_round: int, extra: dict) -> dict:
    """Credit only the host shot for this reviewer's captured candidate and dispatch round."""
    admission = run.get("admission", {})
    roles = admission.get("trial_roles")
    if not roles:
        claims = extra.get("measurement")
        if claims is None:
            claims = extra.get("measurement_claims")
        reserved = {"receipt_sha256", "measurement_ref", "measurement_sha256", "producer_kind", "verified",
                    "host_verified", "is_promotion_eligible_measurement", "measured_gain"}
        return _strip_keys(claims, _REVIEWER_FORBIDDEN_NESTED_KEYS | reserved) if claims is not None else {}
    writer = roles["writer"]
    if not admission.get("measurement_contract") or workspace.get("instance") != writer:
        return {}
    snapshot = next((row for row in (run, *run.get("round_history", ())) if row["round"] == dispatch_round), None)
    if snapshot is None:
        raise ValueError("Missing reviewer measurement round")
    node = snapshot["node_states"][writer]
    receipt = node.get("workspace_receipt") or {}
    check = receipt.get("acceptance_check") or {}
    if not check.get("measurement_ref"):
        return {}
    if (node["status"] != "completed" or node["last_run_id"] != receipt["agent_run_id"]
            or receipt["instance"] != writer or receipt["round"] != dispatch_round
            or _workspace_candidate_digest(workspace) != receipt["round_end_head"]
            or any(receipt[k] != workspace.get(k) for k in ("agent_run_id", "round_end_head", "round_start_head", "artifact_sha256"))
            or check.get("producer_kind") not in ("pinned_local_verifier", "host_collector_verified")
            or not acceptance.producer_acceptance_passed(receipt, admission["acceptance_command"], writer)):
        raise ValueError("Reviewer measurement lacks a matching verified writer capture")
    shot = _rounds.journaled_shot(run, receipt, check)
    if shot["attempt_id"] == receipt["agent_run_id"] and shot["artifact_sha256"] != receipt["artifact_sha256"]:
        raise ValueError("Reviewer measurement differs from its original capture")
    return {"provenance": "host_verified", "receipt_sha256": shot["measurement_ref"],
            "producer_kind": check["producer_kind"], "status": shot["status"],
            "candidate_commit": shot["candidate_commit"], "comparator_commit": shot["comparator_commit"]}


def project_reviewer_factual_manifest(
    run: dict[str, Any],
    leaf: dict[str, Any],
    *,
    workspace_receipts: list[dict[str, Any]],
    dispatch_round: int,
    host_check_receipts: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build the 4-field host-projected Reviewer Factual Manifest (contract, subject, checks, measurement)."""
    if type(dispatch_round) is not int or dispatch_round < 1:
        raise ValueError(f"Reviewer factual manifest requires a positive integer dispatch_round, got {dispatch_round!r}")
    projection = _REVIEWER_PROJECTION
    extra = _extract_extra(run)
    ws_list = list(workspace_receipts)
    contract = _build_contract_section(run, leaf, extra, projection)
    if "review_scope" in extra:
        contract["review_scope"] = extra["review_scope"]
    subject, candidate = _build_subject_section(run, extra, ws_list)
    context = run.get("initial_context", {})
    if context.get("review_packet", {}).get("requirements_sha256"):
        subject["review_candidate_sha256"] = canonical_sha256(ledger.candidate(context))
    if context.get("prior_review"):
        if has_attachment_exclusions(run, effective_run_projection(run, leaf)):
            raise ValueError("Cannot expose prior review obligations across attachment exclusions")
        handle = ledger.history_artifacts(context).get(leaf["path"])
        brief = ledger.brief(context, leaf["path"], target_owners=tiering.transfer_targets(run), paged=handle is not None)
        if handle is not None:
            ref = brief.get("history_artifact")
            if (not ref or handle.get("sha256") != ref["sha256"] or handle.get("size_bytes") != ref["size"]
                    or handle.get("provenance") != {"reviewer_instance": leaf["path"], "history_sha256": brief["history_sha256"]}):
                raise ValueError("Paged review history differs from the assigned ledger")
        subject["re_review"] = brief
    subject.update(reviewer_packet_facts(run, leaf, ws_list))
    if bundle := reviewer_preflight(run, leaf, ws_list):
        subject["preflight"] = bundle
    visibility = (run, leaf, projection)
    checks = _project_host_checks(
        visibility, candidate, workspace=ws_list[-1] if ws_list else {},
        host_check_receipts=host_check_receipts, dispatch_round=dispatch_round,
    )
    raw_extra = extra.get("check_receipts") if isinstance(extra.get("check_receipts"), list) else extra.get("checks")
    if isinstance(raw_extra, list):
        checks.extend(
            _project_check_receipt(item, candidate, flags=(False, False, dispatch_round), visibility=visibility)
            for item in raw_extra if isinstance(item, dict)
        )
    return {
        "contract": contract,
        "subject": subject,
        "checks": checks,
        "measurement": _reviewer_measurement(run, ws_list[-1] if ws_list else {}, dispatch_round, extra),
    }


def should_render_reviewer_manifest(
    run: dict[str, Any],
    leaf: dict[str, Any],
    projection: LeafProjection,
    *,
    workspace_receipts: list[dict[str, Any]] | None = None,
) -> bool:
    """Emit the 4-field factual manifest for every reviewer projected under reviewer_factual_manifest."""
    del run, leaf, workspace_receipts
    return projection.mode == PROJECTION_REVIEWER_FACTUAL


def render_reviewer_factual_manifest_lines(
    run: dict[str, Any],
    leaf: dict[str, Any],
    *,
    workspace_receipts: list[dict[str, Any]],
    dispatch_round: int,
    host_check_receipts: list[dict[str, Any]],
) -> list[str]:
    manifest = project_reviewer_factual_manifest(
        run,
        leaf,
        workspace_receipts=workspace_receipts,
        dispatch_round=dispatch_round,
        host_check_receipts=host_check_receipts,
    )
    return ["", REVIEWER_MANIFEST_HEADING, json.dumps(manifest, sort_keys=True, ensure_ascii=False)]


def leaf_inputs_extra(run: dict, leaf: dict) -> dict:
    """The blind brief is delivered in the task alone, with no side channel through the envelope."""
    projection = effective_run_projection(run, leaf)
    if projection.mode in _BLIND_PROJECTION_MODES:
        return {}
    extra = run["initial_context"]["extra"]
    if mode_b_actor(run, leaf, projection):
        return extra
    return _strip_keys(extra, _MODE_A_EXCLUDED_KEYS)


def sanitized_structured_extra(
    extra: dict[str, Any],
    projection: LeafProjection,
) -> dict[str, Any]:
    if projection.mode in _BLIND_PROJECTION_MODES:
        return {}
    if projection.mode == PROJECTION_REVIEWER_FACTUAL:
        # Factual-manifest fields, internal routing metadata, and author/check narratives are projected or stripped.
        excluded = _FACTUAL_EXTRA_KEYS | _REVIEWER_FORBIDDEN_NESTED_KEYS | _PROJECTION_INTERNAL_EXTRA_KEYS
        return {k: _strip_reviewer_nested_keys(v) for k, v in extra.items() if k not in excluded}
    return {k: _strip_keys(v, _ADVICE_KEYS) for k, v in extra.items() if k not in _PROJECTION_INTERNAL_EXTRA_KEYS}


def problem_brief_facts(source: dict, *, include_extended: bool = True) -> dict:
    """Keep only supported objective facts safe for both blind and factual projections."""
    forbidden = _REVIEWER_FORBIDDEN_NESTED_KEYS | _BLIND_FORBIDDEN_KEYS
    keys = profiles.PROBLEM_BRIEF_FACT_KEYS if include_extended else profiles.LEGACY_PROBLEM_BRIEF_KEYS
    return {
        key: _strip_keys(source[key], forbidden)
        for key in keys
        if source.get(key) is not None and (key not in profiles.PROBLEM_BRIEF_LIST_KEYS or isinstance(source[key], list))
    }


def council_facts(extra: dict) -> dict:
    """Filter the actual root parameters too, so a sidecar cannot restore advice stripped from the prompt."""
    return _strip_reviewer_nested_keys(extra)


def admitted_problem_brief(run: dict[str, Any]) -> dict[str, Any] | None:
    """Authenticate the same operator brief for every projection, separate from slice policy."""
    ctx = run.get("initial_context") or {}
    digest = (run.get("admission") or {}).get("problem_brief_sha256")
    supplied = (run.get("config") or {}).get("inputs", {}).get("problem_brief")
    if "problem_brief" in ctx or supplied is not None or digest is not None:
        frozen = ctx.get("problem_brief")
        if not isinstance(frozen, dict) or digest != canonical_sha256(frozen) or digest != canonical_sha256(supplied):
            raise ValueError("Problem brief differs from admission")
        return frozen
    return None


def admitted_acceptance_checklist(run: dict[str, Any]) -> list[dict[str, str]] | None:
    """Authenticate the host-frozen acceptance checklist against admission metadata."""
    ctx = run.get("initial_context") or {}
    digest = (run.get("admission") or {}).get("acceptance_checklist_sha256")
    supplied = (run.get("config") or {}).get("inputs", {}).get("acceptance_checklist")
    if "acceptance_checklist" in ctx or supplied is not None or digest is not None:
        frozen = ctx.get("acceptance_checklist")
        if (
            not isinstance(frozen, list)
            or not frozen
            or not isinstance(digest, str)
            or digest != canonical_sha256(frozen)
            or digest != canonical_sha256(supplied)
        ):
            raise ValueError("Acceptance checklist differs from admission")
        try:
            normalized = profiles.normalize_acceptance_checklist(frozen)
        except ValueError as error:
            raise ValueError(f"Acceptance checklist differs from admission: {error}") from error
        if canonical_sha256(normalized) != digest:
            raise ValueError("Acceptance checklist differs from admission")
        return frozen
    return None


@dataclass(frozen=True)
class ChecklistScope:
    """Resolved non-blind recipient and reviewer scope for a host-frozen acceptance checklist."""

    recipients: tuple[str, ...]
    applicable_reviewers: tuple[str, ...]
    blocking_reviewers: tuple[str, ...]


def is_blind_projection_mode(mode: str) -> bool:
    """Return True for strict blind_problem_brief or opt-in fact_rich_narrative_blind."""
    return mode in _BLIND_PROJECTION_MODES


def _is_actual_checklist_leaf(item: Any) -> bool:
    return (
        isinstance(item, dict)
        and isinstance(item.get("path"), str)
        and item.get("kind") in (None, "agent", "tool")
        and ("role" in item or "capability" in item)
    )


def _leaf_receives_checklist(run: dict[str, Any], leaf: dict[str, Any]) -> bool:
    return not is_blind_projection_mode(effective_run_projection(run, leaf).mode)


def leaf_acceptance_checklist(run: dict[str, Any], leaf: dict[str, Any]) -> list[dict[str, str]] | None:
    """Return the admitted acceptance checklist only for non-blind leaves permitted to receive it."""
    checklist = admitted_acceptance_checklist(run)
    if checklist is None:
        return None
    if not _leaf_receives_checklist(run, leaf):
        return None
    return checklist


def resolve_checklist_scope(
    run: dict[str, Any],
    leaves: Sequence[dict[str, Any]] | None = None,
    *,
    authenticate: bool = False,
) -> ChecklistScope | None:
    """Resolve checklist recipients, applicable reviewers, and blocking reviewers from actual leaf views."""
    if authenticate:
        if admitted_acceptance_checklist(run) is None:
            return None
    elif not (run.get("config") or {}).get("inputs", {}).get("acceptance_checklist"):
        return None
    raw_leaves = list(leaves) if leaves is not None else list(run.get("leaves") or ())
    actual_leaves = [item for item in raw_leaves if _is_actual_checklist_leaf(item)]
    view = {**run, "leaves": actual_leaves}
    recipients = sorted(
        leaf["path"] for leaf in actual_leaves
        if _leaf_receives_checklist(view, leaf)
    )
    applicable_reviewers = sorted(
        leaf["path"] for leaf in actual_leaves
        if leaf.get("role") == "reviewer" and _leaf_receives_checklist(view, leaf)
    )
    blocking_reviewers = sorted(
        leaf["path"] for leaf in actual_leaves
        if leaf.get("role") == "reviewer"
        and leaf.get("review_requirement", "required") == "required"
        and _leaf_receives_checklist(view, leaf)
    )
    return ChecklistScope(
        recipients=tuple(recipients),
        applicable_reviewers=tuple(applicable_reviewers),
        blocking_reviewers=tuple(blocking_reviewers),
    )


def checklist_recipient_leaves(
    run: dict[str, Any],
    leaves: Sequence[dict[str, Any]] | None = None,
) -> list[str]:
    """Return sorted leaf paths eligible to receive the host-frozen acceptance checklist."""
    scope = resolve_checklist_scope(run, leaves, authenticate=True)
    return list(scope.recipients) if scope is not None else []


def checklist_required_reviewer_paths(
    run: dict[str, Any],
    leaves: Sequence[dict[str, Any]],
) -> frozenset[str] | None:
    """Return non-blind reviewer paths gated by acceptance_checklist, or None when no checklist is configured."""
    scope = resolve_checklist_scope(run, leaves, authenticate=False)
    return frozenset(scope.applicable_reviewers) if scope is not None else None


def verify_admitted_checklist_binding(
    run: dict[str, Any],
    admitted_record: dict[str, Any] | None,
) -> list[dict[str, str]] | None:
    """Verify the host-frozen checklist digest and recipient leaves against the original admission record."""
    checklist = admitted_acceptance_checklist(run)
    admission_meta = run.get("admission")
    admitted_sha = admission_meta.get("acceptance_checklist_sha256") if isinstance(admission_meta, dict) else None
    if admitted_record is None:
        if checklist is not None or (isinstance(admission_meta, dict) and admission_meta.get("leaf_bindings_sha256")):
            raise ValueError("Autopilot admission bindings missing from persisted run")
        return checklist
    if admitted_record.get("acceptance_checklist_sha256") != admitted_sha:
        raise ValueError("Acceptance checklist differs from admission")
    if (
        admitted_sha is not None or "acceptance_checklist_leaves" in admitted_record
    ) and admitted_record.get("acceptance_checklist_leaves") != checklist_recipient_leaves(run):
        raise ValueError("Acceptance checklist recipient leaves differ from admission")
    return checklist


def render_acceptance_checklist_lines(run: dict[str, Any], leaf: dict[str, Any]) -> list[str]:
    """Project the host-frozen acceptance checklist into non-blind writer and reviewer leaves."""
    checklist = leaf_acceptance_checklist(run, leaf)
    if checklist is None:
        return []
    digest = run["admission"]["acceptance_checklist_sha256"]
    lines = [
        "",
        ACCEPTANCE_CHECKLIST_HEADING,
        f"Checklist-SHA-256: {digest}",
        json.dumps(checklist, sort_keys=True, ensure_ascii=False),
    ]
    if leaf.get("role") == "reviewer":
        lines.append(
            "Reviewer checklist gate: verify every admitted item independently against the actual diff and "
            'host/round evidence. To approve, artifacts.response must be a JSON object containing '
            '"checklist_results": [{"id": "<item id>", "status": "passed"|"failed"|"unverified", '
            '"evidence": "<non-empty citation>"}] covering every admitted item ID with status="passed" '
            "and non-empty evidence."
        )
    else:
        lines.append(
            "Host-frozen deliverables (read-only; cannot be edited by the writer). Satisfy every item and "
            "leave verifiable evidence for independent review."
        )
    return lines


def render_blind_problem_brief_lines(run: dict[str, Any], *, require_admitted: bool = False) -> list[str]:
    """Render only the explicit brief or, when permitted, the blind projection of allowed facts."""
    if frozen := admitted_problem_brief(run):
        return ["", BLIND_BRIEF_HEADING, json.dumps(frozen, sort_keys=True, ensure_ascii=False)]
    if require_admitted:
        raise ValueError("fact_rich_narrative_blind requires an authenticated admitted problem_brief")
    ctx = run.get("initial_context") or {}
    extra = _extract_extra(run)
    raw_brief_obj = extra.get("problem_brief")
    raw_brief: dict[str, Any] = raw_brief_obj if isinstance(raw_brief_obj, dict) else {}
    brief = problem_brief_facts({**extra, **raw_brief, "objective": ctx.get("goal") or None}, include_extended=False)
    return ["", BLIND_BRIEF_HEADING, json.dumps(brief, sort_keys=True, ensure_ascii=False)]


def render_factual_upstream_entry(
    reference: dict[str, str] | None,
    producer_path: str,
    run_id: Any,
) -> list[str]:
    """Render an upstream author identity line without persuasive narrative or artifacts.response prose."""
    if reference is not None:
        return [
            f"- {reference['instance']} [run={reference['run_id']} input_sha256={reference['input_digest']} "
            f"result_sha256={reference['result_sha256']} narrative_stripped=true]"
        ]
    return [f"- {producer_path} [attempt={run_id} narrative_stripped=true]"]
