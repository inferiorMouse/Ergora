"""Fresh, text-only reviewer runs. Only supply evidence intended for the independent reviewers.

No prior review, agent session, workspace tools, project Skills or automatic acceptance.
A review outcome is advisory; final acceptance and reconciliation stay with Autopilot.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ergora.storage.state import State


@dataclass(frozen=True)
class BlindGatePlan:
    home: Path
    config: dict[str, Any]
    evidence_files: tuple[Path, ...]
    preview: dict[str, Any]
    api_call: str = 'ergora.autopilot.coordination.engine.start_run(state, raw_config=config, options=StartOptions(evidence_files=evidence_files))'


@dataclass(frozen=True)
class BlindGateResult:
    verdict: str
    run_id: str
    status: str
    summary: str
    artifact_paths: tuple[Path, ...]
    pending_decision: dict[str, Any] | None


def _overrides(args: Sequence[str]) -> dict[str, dict]:
    """Only expose budget and inference choices; never pass through arbitrary start flags."""
    budget: dict[str, int] = {}
    routing: dict[str, str] = {}
    if len(args) % 2:
        raise ValueError('Expected gate options in --flag value pairs')
    for flag, value in zip(args[::2], args[1::2], strict=True):
        key = flag.removeprefix('--').replace('-', '_')
        if flag in ('--wall-seconds', '--max-concurrency', '--leaf-timeout-seconds') and key not in budget:
            budget[key] = int(value)
        elif flag in ('--review-backend', '--review-model', '--review-effort', '--codex-config') and key not in routing:
            routing[key] = value
        else:
            raise ValueError(f'Unsupported or duplicate gate option: {flag}')
    return {'budget': budget, 'routing': routing}


def prepare_blind_gate(
    home: Path | None, project_id: str, *, goal: str, evidence_files: Sequence[Path] = (),
    workflow: str = 'engineering-review', leaf_skill: str | None = None, extra_args: Sequence[str] = (),
) -> BlindGatePlan:
    """Preview a registered project without installation or dispatch. Runtime admission still applies.

    A bundled Skill ID selects all reviewers; use root/leaf=ID to target one.
    """
    from ergora._paths import DATA_ROOT
    from ergora.autopilot.coordination import engine
    from ergora.autopilot.policy import profiles
    from ergora.definitions import bundles, skill_material, workflows

    preset = workflows.presets_by_id().get(workflow)
    if not preset or preset['runtime'] != 'review-leaves' or preset['roles'] != ['reviewer']:
        raise ValueError('Blind gates require a bundled reviewer-only workflow')
    config: dict[str, Any] = dict(project=project_id, workflow=workflow, goal=goal, mode='text-only',
                                  project_skills=False, auto_accept=False, **_overrides(extra_args))
    if leaf_skill is not None:
        target, _, skill = leaf_skill.rpartition('=')
        if skill not in preset['available_shared_skills']:
            raise ValueError(f'Unknown bundled Skill: {skill}')
        root = bundles.read_json(DATA_ROOT / 'presets/workflows' / preset['root']['id'] / 'workflow.json')
        agents = {'root/' + node['id'] for node in root['nodes'] if node.get('role') == 'reviewer'}
        bindings = dict.fromkeys([target] if '=' in leaf_skill else sorted(agents), skill)
        skill_material.validate_leaf_targets(bindings, agents)
        config['leaf_skills'] = bindings
    state = State(home, read_only=True)
    paths = tuple(Path(path).expanduser().absolute() for path in evidence_files)
    # The generic preview permits paged evidence, unavailable to this text-only gate.
    if len(paths) > profiles.MAX_CONTEXT_FILES:
        raise ValueError(f'Gate evidence exceeds {profiles.MAX_CONTEXT_FILES} files')
    sizes = [path.lstat().st_size for path in paths]
    if sum(sizes) > engine.MAX_TOTAL_CONTEXT_BYTES or any(size > engine.MAX_CONTEXT_FILE_BYTES for size in sizes):
        raise ValueError('Evidence exceeds text-only context limits')
    preview = engine.preview_start(state, raw_config=config, options=engine.StartOptions(evidence_files=paths))
    return BlindGatePlan(state.root, config, paths, preview)


def run_blind_gate(
    home: Path | None, project_id: str, *, goal: str, evidence_files: Sequence[Path] = (),
    workflow: str = 'engineering-review', leaf_skill: str | None = None, extra_args: Sequence[str] = (),
) -> BlindGateResult:
    """Start once and report the original review, including incomplete or pending decisions."""
    from ergora.autopilot.coordination import engine
    from ergora.autopilot.policy import profiles

    plan = prepare_blind_gate(home, project_id, goal=goal, evidence_files=evidence_files, workflow=workflow,
                              leaf_skill=leaf_skill, extra_args=extra_args)
    state = State(plan.home, existing_only=True)
    run = engine.start_run(state, raw_config=plan.config, options=engine.StartOptions(evidence_files=plan.evidence_files))
    review = engine.summarize_review_outcome(run)
    summary = engine.format_review_outcome(review) or run.get('stop_reason') or run['status']
    directory = profiles.autopilot_root(state) / 'runs' / run['run_id']
    artifacts = tuple(directory / name for name in ('manifest', 'inputs', 'artifacts') if (directory / name).is_dir())
    return BlindGateResult(review['review_outcome'] or 'incomplete', run['run_id'], run['status'], summary,
                           artifacts, run.get('pending_decision'))
