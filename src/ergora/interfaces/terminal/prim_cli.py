"""Register `prim` with the host parser. Dispatch with args.func(args)."""

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ergora import primitives as prim
from ergora.storage.assets import decode_record

__all__ = ['register_prim_parser']


def _parser(parent: argparse._SubParsersAction, name: str, help_text: str) -> argparse.ArgumentParser:
    parser = parent.add_parser(name, help=help_text, allow_abbrev=False)
    parser.add_argument('--json', action='store_true', default=argparse.SUPPRESS, help='Emit compact JSON')
    return parser


def register_prim_parser(subparsers: argparse._SubParsersAction) -> None:
    root = _parser(subparsers, 'prim', 'Measure, log experiments, share findings and request isolated reviews')
    root.set_defaults(command='prim', func=_dispatch)
    groups = root.add_subparsers(dest='primitive', required=True)
    measure = _parser(groups, 'measure', 'Run once; put argv after --')
    measure.add_argument('--name', required=True)
    measure.add_argument('--cwd', type=Path, default=Path('.'))
    measure.add_argument('--receipt-dir', type=Path, required=True)
    measure.add_argument('--require-clean-git', action='store_true')
    measure.add_argument('--timeout-seconds', type=float)
    measure.add_argument('--metrics-json', action='store_true', help='Read a JSON object from the last stdout line')
    measure.add_argument('argv', nargs='+')

    ledger = _parser(groups, 'ledger', 'Maintain a receipt-linked experiment ledger')
    actions = ledger.add_subparsers(dest='action', required=True)
    for name, description in [('record', 'Append one observation'), ('list', 'List observations'),
                              ('best', 'Find the best value'), ('verify', 'Verify rows and receipt links')]:
        action = _parser(actions, name, description)
        action.add_argument('--path', type=Path, required=True)
        if name != 'verify':
            action.add_argument('--verdict', choices=('keep', 'reject', 'inconclusive', 'baseline'))
        if name in ('record', 'best'):
            action.add_argument('--metric-name', required=True)
        if name == 'record':
            action.add_argument('--run-id', required=True)
            action.add_argument('--commit', required=True)
            action.add_argument('--baseline-id')
            action.add_argument('--value', type=float, required=True)
            for number in ('baseline-value', 'ci-low', 'ci-high'):
                action.add_argument('--' + number, type=float)
            action.add_argument('--receipt-path', type=Path)
            action.add_argument('--receipt-sha256')
            action.add_argument('--notes', default='')
        elif name == 'list':
            action.add_argument('--limit', type=int)
        elif name == 'best':
            action.add_argument('--lower-is-better', action='store_true')

    board = _parser(groups, 'board', 'Read or update a Markdown board')
    actions = board.add_subparsers(dest='action', required=True)
    for name in ('bulletin-read', 'bulletin-post', 'bulletin-check', 'findings-append', 'findings-tail'):
        action = _parser(actions, name, name.replace('-', ' '))
        action.add_argument('--path', type=Path, required=True)
        if name == 'bulletin-post':
            action.add_argument('--title', required=True)
            action.add_argument('--body', required=True)
            action.add_argument('--author', default='operator')
        elif name == 'bulletin-check':
            action.add_argument('--known-sha256')
        elif name == 'findings-append':
            action.add_argument('--track', required=True)
            action.add_argument('--title', required=True)
            action.add_argument('--bullet', action='append', required=True)
            action.add_argument('--commit')
            action.add_argument('--run-id', action='append', default=[])
            action.add_argument('--tag', action='append', default=[])
        elif name == 'findings-tail':
            action.add_argument('-n', type=int, default=10)

    gate = _parser(groups, 'gate', 'Request a fresh text-only review')
    actions = gate.add_subparsers(dest='action', required=True)
    for name in ('plan', 'run'):
        action = _parser(actions, name, f'{name.capitalize()} an isolated gate')
        action.add_argument('project')
        action.add_argument('--goal', required=True)
        action.add_argument('--workflow', default='engineering-review')
        action.add_argument('--leaf-skill', help='[root/leaf=]BUNDLED_SKILL_ID')
        action.add_argument('--evidence-file', action='append', type=Path, default=[])
        action.add_argument('--extra-args', nargs=argparse.REMAINDER, default=[],
                            help='Final budget or review routing pairs, e.g. --wall-seconds 600')


def _last_line(stdout: str, stderr: str, directory: Path) -> dict[str, Any]:
    return decode_record(stdout.rstrip().rpartition('\n')[2].encode())


def _execute(a: argparse.Namespace) -> Any:
    if a.primitive == 'measure':
        return prim.run_measurement(a.name, a.argv, cwd=a.cwd, receipt_dir=a.receipt_dir,
                                    metric_parser=_last_line if a.metrics_json else None,
                                    timeout_seconds=a.timeout_seconds, require_clean_git=a.require_clean_git)
    if a.primitive == 'gate':
        gate = prim.prepare_blind_gate if a.action == 'plan' else prim.run_blind_gate
        return gate(getattr(a, 'home', None), a.project, goal=a.goal, evidence_files=a.evidence_file,
                    workflow=a.workflow, leaf_skill=a.leaf_skill, extra_args=a.extra_args)
    if a.primitive == 'ledger':
        ledger = prim.ExperimentLedger(a.path)
        if a.action == 'list':
            return ledger.list(a.verdict, a.limit)
        if a.action == 'best':
            return ledger.best(a.metric_name, not a.lower_is_better, a.verdict or 'keep')
        if a.action == 'verify':
            return ledger.verify_integrity()
        return ledger.record(a.run_id, commit=a.commit, baseline_id=a.baseline_id, metric_name=a.metric_name,
                             value=a.value, baseline_value=a.baseline_value, ci_low=a.ci_low, ci_high=a.ci_high,
                             receipt_path=a.receipt_path, receipt_sha256=a.receipt_sha256,
                             verdict=a.verdict or 'inconclusive', notes=a.notes)
    if a.action.startswith('bulletin-'):
        bulletin = prim.OperatorBulletin(a.path)
        if a.action == 'bulletin-check':
            return {'changed': bulletin.changed_since(a.known_sha256)}
        if a.action == 'bulletin-post':
            return bulletin.post(a.title, a.body, author=a.author)
        return bulletin.read()
    board = prim.SharedFindingsBoard(a.path)
    if a.action == 'findings-tail':
        return board.tail(a.n)
    return board.append(a.track, a.title, a.bullet, commit=a.commit, run_ids=a.run_id, tags=a.tag)


def _dispatch(args: argparse.Namespace) -> int:
    compact = getattr(args, 'json', False)
    try:
        result = _execute(args)
        print(json.dumps(result, default=lambda v: str(v) if isinstance(v, Path) else asdict(v),
                         allow_nan=False, indent=None if compact else 2, ensure_ascii=False))
    except (ValueError, OSError, RuntimeError) as error:
        print(json.dumps({'error': str(error)}) if compact else f'ERROR: {error}', file=sys.stderr)
        return 2
    if isinstance(result, prim.MeasurementReceipt):
        return int(result.status != 'succeeded')
    if isinstance(result, prim.BlindGateResult):
        return int(result.verdict != 'all_approved')
    return 0
