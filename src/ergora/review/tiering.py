"""Deterministic engineering review selection over verified packets and ledger rounds."""

from collections import Counter
from collections.abc import Sequence

from ergora.definitions.graph_contracts import ENGINEERING_REVIEW_CONTRACT
from ergora.review import ledger, preflight
from ergora.review.ledger import COMPACT_LEAVES as COMPACT_LEAVES
from ergora.review.ledger import TRIAGE_LEAF as TRIAGE_LEAF
from ergora.storage.git import classify_change_path

VALID_REVIEW_TIERS = frozenset({"auto", "small", "full"})
VALID_TRIAGE_MODES = frozenset({"auto", "on", "off"})
VALID_RE_REVIEW_MODES = frozenset({"auto", "targeted", "full"})
REVIEW_OPTIONS = {"review_tier": VALID_REVIEW_TIERS, "triage_prepass": VALID_TRIAGE_MODES, "re_review_mode": VALID_RE_REVIEW_MODES}
FULL_WORKFLOW_ID = "ergora-orthogonal-review"
COMPACT_WORKFLOW_ID = "ergora-orthogonal-review-compact"
TRIAGED_WORKFLOW_ID = "ergora-orthogonal-review-triaged"
FULL_LEAVES = frozenset({"root/architecture", "root/correctness", "root/code-quality", "root/test-quality"})
ENGINEERING_PRESET = "engineering-review"
ALLOWED_AXES_BY_LEAF_ID = {
    "structure-and-quality": frozenset({"architecture", "code-quality"}),
    "correctness-and-tests": frozenset({"correctness", "test-quality"}),
    "triage": frozenset({"architecture", "code-quality", "correctness", "test-quality"}),
}
ALLOWED_AXES_BY_AGENT_ID = {
    "ergora-structure-quality-reviewer": ALLOWED_AXES_BY_LEAF_ID["structure-and-quality"],
    "ergora-correctness-test-reviewer": ALLOWED_AXES_BY_LEAF_ID["correctness-and-tests"],
    "ergora-review-triage-reviewer": ALLOWED_AXES_BY_LEAF_ID["triage"],
}
SMALL_TIER_MAX_CHANGED_LINES = 400
SMALL_TIER_MAX_FILES = 6
SLICE_HINT = ("use review prepare --from-plan <plan_dir> --slice <id>, then review bundle-slices "
              "and ergora-subsystem-audit for cross-slice checks")


def bundled(workflow: object) -> bool:
    return (isinstance(workflow, dict) and workflow.get("response_contract") == ENGINEERING_REVIEW_CONTRACT
            and workflow.get("preset") == ENGINEERING_PRESET
            and workflow.get("id") in (FULL_WORKFLOW_ID, COMPACT_WORKFLOW_ID, TRIAGED_WORKFLOW_ID))


def transfer_targets(run: dict) -> set[str] | None:
    if not bundled(run.get("workflow", {})):
        return None
    return {leaf["path"] for leaf in run["leaves"] if leaf["role"] == "reviewer"}


def workflow_label(workflow: dict) -> str:
    preset, name = workflow.get("preset"), workflow.get("id")
    if preset == ENGINEERING_PRESET and name and name != FULL_WORKFLOW_ID:
        return f"{preset} ({name})"
    return preset or name or ""


def validate_option(name: str, value: object) -> None:
    if not isinstance(value, str) or value not in REVIEW_OPTIONS[name]:
        raise ValueError(f"routing.{name} must be one of {sorted(REVIEW_OPTIONS[name])}")


def _line_counts(diff: str) -> Counter:
    # A deleted SQL comment can itself begin with "--- ". Only discard file headers outside hunks.
    counts = Counter()
    in_hunk = False
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            in_hunk = False
        elif line.startswith("@@ "):
            in_hunk = True
        elif line.startswith(("+", "-")) and (in_hunk or not line.startswith(("+++ ", "--- "))):
            counts[line[0]] += 1
    return counts


def head_changes(packet: dict) -> dict:
    return {item["path"]: item["after"] for item in packet["changes"]}


def _review_category(path: str) -> str:
    # Test naming heuristics also match executables and policy files that control the build.
    parts = path.lower().split("/")
    name = parts[-1]
    stem = name.split(".", 1)[0]
    if ({"ci", ".ci", ".github", ".gitlab", ".circleci", ".buildkite", "workflows", "build", "conftest",
         "config", "configs", "scripts", "buildscripts", "hooks"}.intersection(parts)
            or any(part.startswith(".gitlab-ci") for part in parts)
            or name.startswith(("dockerfile", "containerfile", "makefile", "jenkinsfile", "conftest.",
                                "ci_", "ci-", "build_", "build-", ".env", "requirements"))
            or stem in {"ci", "build", "config", "configure", "settings", "gradlew", "jenkinsfile"}
            or name in {"setup.py", "cmakelists.txt", "go.mod", "go.sum", "gemfile", "rakefile",
                        "noxfile.py", ".gitignore", ".gitattributes", ".editorconfig", ".dockerignore"}
            or name.endswith((".toml", ".yml", ".yaml", ".ini", ".cfg", ".conf", ".json", ".jsonc", ".lock",
                              ".xml", ".gradle", ".mk", ".cmake", ".config", ".sh", ".bat", ".ps1", ".cmd"))
            or ".config." in name or stem.endswith(("_ci", "-ci", "_build", "-build"))):
        return "configuration"
    return classify_change_path(path)


def analyze_packet_scope(packet: dict) -> dict:
    paths = [item["path"] for item in packet["changes"]]
    categories = {path: _review_category(path) for path in paths}
    counts = Counter(categories.values())
    subsystems = {"/".join(path.split("/")[:-1][:2]) or "<root>"
                  for path, category in categories.items() if category == "prod_code"}
    lines = _line_counts(packet["source"]["diff"])
    return {"added_lines": lines["+"], "removed_lines": lines["-"], "changed_lines": lines["+"] + lines["-"],
            "changed_files": len(paths), "prod_files": counts["prod_code"], "test_files": counts["test"],
            "config_files": counts["configuration"], "doc_files": counts["docs_config"], "prod_subsystems": sorted(subsystems),
            "security_hits": preflight.security_surface_touched(paths)}


def _prior_tier(record: dict) -> tuple[str, str]:
    if record.get("specialist_routing") is not True:
        return "full", "prior review has no bundled pairs"
    owners = {review["reviewer_instance"] for review in record["reviews"]}
    if TRIAGE_LEAF in owners:
        return "full", "graduate triage to the four review axes"
    return ("small" if owners and owners <= COMPACT_LEAVES else "full"), "inherit prior reviewer coverage"


def _select_tier(request: str, scope: dict | None, prior: Sequence[dict]) -> tuple[str, str]:
    if request != "auto":
        return request, "explicit review tier"
    if scope and scope["config_files"]:
        return "full", "CI, build or configuration changes"
    if prior:
        return _prior_tier(prior[-1])
    if scope is None:
        return "full", "no review packet"
    reasons = []
    if scope["changed_lines"] >= SMALL_TIER_MAX_CHANGED_LINES:
        reasons.append(f"at least {SMALL_TIER_MAX_CHANGED_LINES} changed lines")
    if scope["changed_files"] > SMALL_TIER_MAX_FILES:
        reasons.append(f"more than {SMALL_TIER_MAX_FILES} files")
    if len(scope["prod_subsystems"]) > 1:
        reasons.append("multiple production subsystems")
    if scope["security_hits"]:
        reasons.append("security surface touched")
    return ("full", ", ".join(reasons)) if reasons else ("small", "within size and subsystem limits, no security hits")


def _triage(request: str, tier: str) -> tuple[bool, str]:
    if request == "on" and tier != "full":
        raise ValueError("--triage-prepass on requires --review-tier full")
    if request != "auto":
        return request == "on", f"explicit triage setting {request}"
    return False, "triage is opt-in for large untested drafts via --triage-prepass on"


def diagnostic(code: str, decision: str, reason: str, hint: str | None = None, **details) -> dict:
    message = f"{decision} ({reason})."
    if hint:
        message += f" Override with {hint}." if hint.startswith("--") else f" You can {hint}."
        details["override_hint"] = hint
    return {"code": code, "severity": "info", "message": message, "reason": reason, **details}


def select_review_plan(packet: dict | None, *, review_tier: str = "auto", triage_prepass: str = "auto",
                       prior_rounds: Sequence[dict] = (), security_skill_selected: bool = False) -> tuple[dict, list[dict]]:
    validate_option("review_tier", review_tier)
    validate_option("triage_prepass", triage_prepass)
    scope = analyze_packet_scope(packet) if packet is not None else None
    tier, reason = _select_tier(review_tier, scope, prior_rounds)
    enabled, triage_reason = _triage(triage_prepass, tier)
    workflow = COMPACT_WORKFLOW_ID if tier == "small" else TRIAGED_WORKFLOW_ID if enabled else FULL_WORKFLOW_ID
    plan = {"tier": tier, "triage": enabled, "workflow_id": workflow}
    diagnostics = [diagnostic("review_tier_selected", f"Selected {tier} review", reason,
                              "--review-tier small|full", **plan)]
    outcome = "enabled" if enabled else "skipped"
    diagnostics.append(diagnostic(f"review_triage_{outcome}", f"Triage {outcome}", triage_reason,
                                  "--triage-prepass off|on (on requires --review-tier full)", enabled=enabled))
    if scope:
        if scope["security_hits"] and not security_skill_selected:
            leaf = "root/correctness-and-tests" if tier == "small" else "root/correctness"
            diagnostics.append({"code": "security_review_recommended", "severity": "info",
                                "message": f"Security-sensitive paths detected. Consider --leaf-skill {leaf}=ergora-security-review."})
        files, lines, subsystems = scope["changed_files"], scope["changed_lines"], len(scope["prod_subsystems"])
        if files >= 30 or (subsystems >= 3 and lines >= 1500):
            if tier == "small":
                large_reason = "--review-tier small pairs two axes per reviewer, which can dilute coverage across subsystems"
                large_hint = "use --review-tier full for four specialists or review plan by module or file cluster, then " + SLICE_HINT
            else:
                large_reason = "large cross-subsystem diffs can exceed a single review pass's effective attention budget"
                large_hint = "review plan by module or file cluster, then " + SLICE_HINT
            diagnostics.append(diagnostic(
                "review_large_multimodule_scope",
                f"Review spans {files} files, {lines} changed lines and {subsystems} production subsystems",
                large_reason,
                large_hint,
                changed_files=files, changed_lines=lines, production_subsystems=subsystems,
            ))
    if prior_rounds and packet is not None:
        prior_changes = prior_rounds[-1].get("changes") or {}
        if isinstance(prior_changes, dict):
            prior_paths = set(prior_changes)
            current_paths = {item["path"] for item in packet["changes"]}
            retracted = prior_paths - current_paths
            if len(prior_paths) >= 4 and len(retracted) * 2 >= len(prior_paths):
                diagnostics.append(diagnostic(
                    "review_prior_scope_retracted",
                    f"{len(retracted)} of {len(prior_paths)} previously changed files retracted",
                    "large scope subtraction across follow-up rounds can anchor reviewers on deleted mechanisms",
                    "omit --prior-review for a clean-slate review after an architectural reset",
                    retracted_files=len(retracted),
                    prior_files=len(prior_paths),
                ))
    return plan, diagnostics


def review_contract(
    run: dict,
    leaves: list[dict],
    *,
    checklist_required: frozenset[str] | None = None,
) -> dict:
    """Bind the complete declared coverage once, independent of active routes and model rotation."""
    reviewers = {
        leaf["path"]: {
            "agent": leaf["ref"],
            "response_contract": leaf.get("response_contract"),
            "review_requirement": leaf.get("review_requirement", "required"),
            **({"checklist_required": leaf["path"] in checklist_required} if checklist_required is not None else {}),
        }
        for leaf in leaves if leaf.get("role") == "reviewer"
    }
    return {"workflow": run["workflow"], "root_digest": run["admission"]["coverage"]["root_digest"], "reviewers": reviewers}


def _carry_candidates(delta: list[str], contract: dict, previous: dict, mode: str, source: dict | None) -> tuple[set[str], str]:
    if mode == "full":
        return set(), "explicit full re-review"
    owners = contract["reviewers"].keys()
    if ((bundled(contract["workflow"]) and TRIAGE_LEAF in owners)
            or (source and bundled(source.get("workflow")) and TRIAGE_LEAF in previous)):
        return set(), "triage requires full axis coverage"
    if (not bundled(contract["workflow"]) or source != contract
            or owners not in (FULL_LEAVES, COMPACT_LEAVES) or owners != previous.keys()):
        return set(), "workflow, reviewer coverage or contract changed"
    categories = {_review_category(path) for path in delta}
    if categories == {"test"}:
        return {"root/architecture", "root/correctness", "root/code-quality", "root/structure-and-quality"}, "test-only delta"
    if categories == {"docs_config"} and all(path.lower().endswith((".md", ".rst")) for path in delta):
        return {"root/correctness", "root/test-quality", "root/correctness-and-tests"}, "docs-only delta"
    return set(), "code, configuration or mixed remediation" if delta else "no classifiable remediation paths"


def required_reviewers(context: dict, owners: set[str], workflow: dict) -> set[str]:
    required = ledger.blocker_owners(context["prior_review"], context.get("prior_adjudications", ()),
                                     target_owners=owners if bundled(workflow) else None)
    if missing := required - owners:
        raise ValueError(f"Re-review would orphan open blockers owned by {sorted(missing)}")
    return required


def select_targeted_re_review(context: dict, contract: dict, *,
                              forced_active_paths: set[str], re_review_mode: str = "auto") -> tuple[dict, list[dict]]:
    """Only reuse an approval for an unaffected axis from the last verified round."""
    validate_option("re_review_mode", re_review_mode)
    prior_rounds = context["prior_review"]
    target_owners = set(contract["reviewers"])
    last = prior_rounds[-1]
    previous = {row["reviewer_instance"]: row for row in last["reviews"]}
    candidate = ledger.candidate(context)
    if candidate["premise_sha256"] != last["premise_sha256"]:
        eligible, reason = set(), "review evidence or context changed"
    else:
        delta = ledger.remediation_paths(last["changes"], candidate["changes"])
        eligible, reason = _carry_candidates(delta, contract, previous, re_review_mode, context.get("prior_review_contract"))
    required = required_reviewers(context, target_owners, contract["workflow"])
    carried = {}
    for path in sorted((eligible & target_owners) - required - forced_active_paths):
        row = previous[path]
        if row["verdict"] != "approve" or row.get("review_contract_gap"):
            continue
        number = row.get("carried_from_round", len(prior_rounds))
        original = next(r for r in prior_rounds[number - 1]["reviews"] if r["reviewer_instance"] == path)
        carried[path] = {"carried_from_run_id": original["run_id"], "carried_from_round": number,
                         "reason": reason, "prior_observation": original}
    if carried.keys() == target_owners:
        carried.clear()
    active = sorted(target_owners - carried.keys())
    if eligible and not carried:
        reason += " with no reusable independent approvals"
    code = "review_targeted_axes_carried" if carried else "review_targeted_full"
    message = f"Carried approvals for {', '.join(carried)}" if carried else "Running all review axes"
    return {"active_paths": active, "carried_review_axes": carried}, [
        diagnostic(code, message, reason, "--re-review-mode full|targeted", active_paths=active, carried_paths=sorted(carried))
    ]
