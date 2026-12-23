"""Host primitive contracts on real files, child processes, Git worktrees and review runs."""

import argparse
import json
import os
import stat
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fixtures.autopilot_support import CLEAN_REVIEW, make_project, write_stub_cli
from fixtures.review_support import packet_commit, packet_git

from ergora.autopilot.coordination import engine
from ergora.identity import canonical_json_bytes, sha256_bytes
from ergora.interfaces.presentation.command_completion import resolve_command_argv
from ergora.interfaces.terminal.prim_cli import register_prim_parser
from ergora.primitives import (
    ExperimentLedger,
    OperatorBulletin,
    SharedFindingsBoard,
    prepare_blind_gate,
    run_blind_gate,
    run_measurement,
    verify_receipt,
)


def _command(code: str) -> list[str]:
    return [sys.executable, '-c', code]


def test_measurement_git_and_original_outputs(tmp_path: Path) -> None:
    repo = tmp_path / 'repo'
    repo.mkdir()
    packet_git(repo, 'init', '-q')
    (repo / 'input').write_text('sample')
    packet_git(repo, 'add', '.')
    head = packet_commit(repo, 'Add sample input')
    directory = tmp_path / 'receipt'
    command = _command("import os,sys; print(os.environ['SCORE']); print('diagnostic', file=sys.stderr)")

    def parse(stdout: str, stderr: str, location: Path) -> dict:
        assert location == directory and stderr == 'diagnostic\n'
        return {'score': float(stdout)}

    receipt = run_measurement('trial', command, cwd=repo, receipt_dir=directory, metric_parser=parse,
                              env={'SCORE': '4.2'}, require_clean_git=True, metadata={'case': 7})
    assert receipt.git_head == head and receipt.git_dirty is False
    assert receipt.status == 'succeeded' and receipt.exit_code == 0 and receipt.wall_seconds > 0
    assert receipt.stderr_path.read_bytes() == b'diagnostic\n'
    assert receipt.stdout_path.read_bytes() == b'4.2\n'
    raw = receipt.receipt_path.read_bytes()
    assert receipt.receipt_sha256 == sha256_bytes(raw) == (directory / 'receipt.sha256').read_text().strip()
    if os.name != 'nt':
        assert stat.S_IMODE(receipt.receipt_path.stat().st_mode) == 0o444
    doc = verify_receipt(receipt.receipt_path)
    assert doc['command'] == command and doc['metrics'] == {'score': 4.2} and doc['metadata'] == {'case': 7}
    with pytest.raises(FileExistsError):
        run_measurement('again', command, cwd=repo, receipt_dir=directory)
    assert receipt.receipt_path.read_bytes() == raw
    (repo / 'untracked').touch()
    with pytest.raises(ValueError, match='clean Git'):
        run_measurement('dirty', command, cwd=repo, receipt_dir=tmp_path / 'dirty', require_clean_git=True)
    assert not (tmp_path / 'dirty').exists()
    receipt.stdout_path.write_text('different')
    with pytest.raises(ValueError, match='output integrity'):
        verify_receipt(receipt.receipt_path)


def test_clean_measurement_does_not_dirty_its_checkout(tmp_path: Path) -> None:
    packet_git(tmp_path, 'init', '-q')
    (tmp_path / '.gitignore').write_text('ignored/\n')
    packet_git(tmp_path, 'add', '.')
    packet_commit(tmp_path, 'Ignore measurement output')
    command = ['git', 'status', '--porcelain']
    with pytest.raises(ValueError, match='ignored or out-of-tree'):
        run_measurement('trial', command, cwd=tmp_path, receipt_dir=tmp_path / 'visible', require_clean_git=True)
    assert not (tmp_path / 'visible').exists()
    receipt = run_measurement('trial', command, cwd=tmp_path, receipt_dir=tmp_path / 'ignored', require_clean_git=True)
    assert receipt.git_dirty is False and receipt.exit_code == 0 and not receipt.stdout_path.read_bytes()


def test_lossy_json_cannot_publish_invalid_records(tmp_path: Path) -> None:
    metadata = {'nested': {2: 'a', 10: 'b'}}
    ledger = ExperimentLedger(tmp_path / 'experiments.jsonl')
    with pytest.raises(ValueError, match='string object keys'):
        ledger.record('trial', commit='a', baseline_id=None, metric_name='x', value=1, metadata=metadata)
    assert not ledger.path.exists()
    with pytest.raises(ValueError, match='string object keys'):
        run_measurement('trial', _command('pass'), cwd=tmp_path, receipt_dir=tmp_path / 'trial', metadata=metadata)
    assert not (tmp_path / 'trial/attempt.json').exists()
    with pytest.raises(ValueError, match='string object keys'):
        run_measurement('trial', _command('pass'), cwd=tmp_path, receipt_dir=tmp_path / 'trial',
                        metric_parser=lambda *_: metadata)
    assert not (tmp_path / 'trial/receipt.json').exists()


def test_measurement_failure_timeout_and_parser_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match='clean Git'):
        run_measurement('missing', _command('pass'), cwd=tmp_path, receipt_dir=tmp_path / 'x', require_clean_git=True)
    failed = run_measurement('bad', _command('raise SystemExit(8)'), cwd=tmp_path, receipt_dir=tmp_path / 'bad')
    assert failed.git_head is failed.git_dirty is None and failed.exit_code == 8
    assert verify_receipt(failed.receipt_path)['status'] == 'failed'
    with pytest.raises(ValueError, match='failed measurement'):
        ExperimentLedger(tmp_path / 'ledger').record('bad', commit='x', baseline_id=None, metric_name='time', value=1,
                                                   verdict='keep', receipt_path=failed.receipt_path)
    timed = run_measurement('slow', _command('import time; time.sleep(15)'), cwd=tmp_path,
                            receipt_dir=tmp_path / 'slow', timeout_seconds=0.25)
    assert verify_receipt(timed.receipt_path)['status'] == 'timed_out'
    directory = tmp_path / 'invalid'
    with pytest.raises(ValueError):
        run_measurement('invalid', _command('pass'), cwd=tmp_path, receipt_dir=directory,
                        metric_parser=lambda *_: {'score': float('nan')})
    assert not (directory / 'receipt.json').exists()
    with pytest.raises(FileExistsError):
        run_measurement('retry', _command('pass'), cwd=tmp_path, receipt_dir=directory)


def test_receipt_integrity_and_ledger_binding(tmp_path: Path) -> None:
    receipt = run_measurement('trial', _command('print(8)'), cwd=tmp_path, receipt_dir=tmp_path / 'r',
                              metric_parser=lambda out, *_: {'score': int(out)})
    path = receipt.receipt_path
    ledger = ExperimentLedger(tmp_path / 'ledger.jsonl')

    def record(value: float = 8, digest: str | None = None):
        return ledger.record('run', commit='abc', baseline_id=None, metric_name='score', value=value,
                             receipt_path=path, receipt_sha256=digest, verdict='keep')

    with pytest.raises(ValueError, match='SHA-256'):
        record(digest='0' * 64)
    with pytest.raises(ValueError, match='Metric'):
        record(9)
    assert ledger.list() == []
    entry = record()
    assert entry.receipt_sha256 == receipt.receipt_sha256
    assert ledger.verify_integrity()['entries'] == 1
    ledger.record('unrelated', commit='b', baseline_id=None, metric_name='time', value=1, verdict='keep')
    before = ledger.path.read_bytes()
    path.chmod(0o600)
    doc = json.loads(path.read_bytes())
    doc['name'] = 'rewritten'
    path.write_bytes(canonical_json_bytes(doc))
    with pytest.raises(ValueError, match='SHA-256'):
        verify_receipt(path)
    with pytest.raises(ValueError, match='SHA-256'):
        ledger.verify_integrity()
    digest_path = path.with_suffix('.sha256')
    digest_path.chmod(0o600)
    digest_path.write_text(sha256_bytes(path.read_bytes()) + '\n')
    assert verify_receipt(path)['name'] == 'rewritten'
    with pytest.raises(ValueError, match='SHA-256'):
        ledger.best('time')
    with pytest.raises(ValueError, match='SHA-256'):
        ledger.list('baseline')
    with pytest.raises(ValueError, match='SHA-256'):
        ledger.record('new', commit='c', baseline_id=None, metric_name='time', value=1)
    assert ledger.path.read_bytes() == before
    with pytest.raises(ValueError, match='SHA-256'):
        ledger.verify_integrity()
    doc['exit_code'] = False
    path.write_bytes(canonical_json_bytes(doc))
    digest_path.write_text(sha256_bytes(path.read_bytes()) + '\n')
    with pytest.raises(ValueError, match='schema'):
        verify_receipt(path)
    path.unlink()
    with pytest.raises(FileNotFoundError):
        ledger.verify_integrity()
    with pytest.raises(FileNotFoundError):
        ledger.list()
    with pytest.raises(FileNotFoundError):
        ledger.record('new', commit='c', baseline_id=None, metric_name='time', value=1)
    assert ledger.path.read_bytes() == before
    with pytest.raises(FileNotFoundError):
        ExperimentLedger(tmp_path / 'fresh').record('missing', commit='abc', baseline_id=None, metric_name='score',
                                                    value=8, receipt_path=path)


def test_ledger_concurrent_records_queries_and_corruption(tmp_path: Path) -> None:
    ledger = ExperimentLedger(tmp_path / 'ledger.jsonl')
    with pytest.raises(FileNotFoundError):
        ledger.verify_integrity()
    ledger.record('base', commit='a', baseline_id=None, metric_name='latency', value=10, verdict='baseline')

    def append(n: int):
        return ledger.record(f'run-{n}', commit='b', baseline_id='base', metric_name='latency', value=n,
                             baseline_value=10, ci_low=n - 1, ci_high=n + 1, verdict='keep')

    with ThreadPoolExecutor(max_workers=6) as pool:
        entries = list(pool.map(append, range(12)))
    assert ledger.verify_integrity()['entries'] == 13
    assert ledger.best('latency') == entries[-1]
    assert ledger.best('latency', False) == entries[0]
    assert ledger.best('absent') is None
    assert ledger.list(limit=0) == [] and ledger.list('keep', 3) == ledger.list()[-3:]
    assert ledger.compare('run-5', 'base')['relative_delta'] == -0.5
    with pytest.raises(ValueError, match='Duplicate'):
        append(1)
    with pytest.raises(ValueError, match='schema'):
        ledger.record('invalid', commit='a', baseline_id=None, metric_name='x', value=float('inf'))
    original = ledger.path.read_bytes()
    for damaged in (original[:-1], original + b'not-json\n', original.replace(b'"value":10', b'"value":99')):
        ledger.path.write_bytes(damaged)
        with pytest.raises(ValueError, match='Invalid ledger row'):
            ledger.verify_integrity()
        with pytest.raises(ValueError, match='Invalid ledger row'):
            append(20)
        assert ledger.path.read_bytes() == damaged


def test_markdown_boards_and_concurrent_writers(tmp_path: Path) -> None:
    bulletin = OperatorBulletin(tmp_path / 'ops.md')
    assert not bulletin.changed_since(None)
    first = bulletin.post('Pause', 'Inspect failures.')
    assert first == bulletin.read() and not bulletin.changed_since(first.sha256)
    second = bulletin.post('Resume', 'Retry after review.', author='lead')
    assert second.sha256 == sha256_bytes(bulletin.path.read_bytes()) and second.updated_at
    assert bulletin.changed_since(first.sha256) and 'lead' in second.content
    board = SharedFindingsBoard(tmp_path / 'tracks' / 'board.md')
    assert board.tail() == []

    def publish(n: int):
        return board.append(f'track-{n}', f'Trial {n}', ['First fact', 'Second fact'],
                            commit='abc', run_ids=[str(n)], tags=['fast' if n % 2 == 0 else 'slow'])

    with ThreadPoolExecutor(max_workers=8) as pool:
        entries = list(pool.map(publish, range(40)))
    assert set(board.tail(50)) == set(entries)
    assert len(board.tail()) == 10 and board.tail(0) == []
    assert set(board.search('FAST')) == set(entries[::2])
    assert board.path.read_text().count('- Second fact') == 40
    with pytest.raises(ValueError):
        board.append('track', 'title', ['fake\n## Entry'])
    damaged = board.path.read_bytes()[:-1]
    board.path.write_bytes(damaged)
    with pytest.raises(ValueError, match='Incomplete'):
        publish(41)
    assert board.path.read_bytes() == damaged


def _cli(capsys: pytest.CaptureFixture[str], *argv: str, code: int = 0):
    parser = argparse.ArgumentParser(prog='ergora')
    parser.add_argument('--home', type=Path)
    register_prim_parser(parser.add_subparsers(dest='group', required=True))
    args = parser.parse_args(resolve_command_argv(parser, list(argv)).argv)
    assert args.command == 'prim' and args.func(args) == code
    output = capsys.readouterr()
    return json.loads(output.err if code == 2 else output.out)


def test_cli_measure_and_ledger(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    result = _cli(capsys, 'prim', 'measure', '--json', '--name', 'throughput', '--cwd', str(tmp_path),
                  '--receipt-dir', str(tmp_path / 'receipt'), '--metrics-json', '--',
                  *_command('print(\'progress\\n{"rate":123}\')'))
    assert result['metrics'] == {'rate': 123}
    failed = _cli(capsys, 'prim', 'measure', '--json', '--name', 'failed', '--cwd', str(tmp_path),
                  '--receipt-dir', str(tmp_path / 'failed'), '--metrics-json', '--',
                  *_command('raise SystemExit(3)'), code=1)
    assert failed['exit_code'] == 3 and verify_receipt(Path(failed['receipt_path']))['status'] == 'failed'
    common = ['--json', '--path', str(tmp_path / 'ledger')]
    row = _cli(capsys, 'prim', 'ledger', 'record', *common, '--run-id', 'trial', '--commit', 'abc',
               '--metric-name', 'rate', '--value', '123', '--verdict', 'keep', '--receipt-path', result['receipt_path'])
    assert row['receipt_sha256'] == result['receipt_sha256']
    assert _cli(capsys, 'prim', 'ledger', 'list', *common) == [row]
    assert _cli(capsys, 'prim', 'ledger', 'best', *common, '--metric-name', 'rate') == row
    assert _cli(capsys, 'prim', 'ledger', 'verify', *common)['entries'] == 1
    Path(result['receipt_path']).unlink()
    assert 'error' in _cli(capsys, 'prim', 'ledger', 'verify', *common, code=2)


def test_cli_boards(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def board(action: str, *options: str):
        return _cli(capsys, 'prim', '--json', 'board', action, '--path', str(tmp_path / action.split('-')[0]), *options)

    snapshot = board('bulletin-post', '--title', 'Stop', '--body', 'Review first')
    assert board('bulletin-read') == snapshot
    assert not board('bulletin-check', '--known-sha256', snapshot['sha256'])['changed']
    entry = board('findings-append', '--track', 'one', '--title', 'Results', '--bullet', 'A', '--bullet', 'B')
    assert board('findings-tail') == [entry]


def test_gate_preview_is_read_only_and_narrow(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state, repo = make_project(tmp_path)
    evidence = repo / 'notes.md'
    plan = prepare_blind_gate(state.root, 'demo-proj', goal='Review', evidence_files=[evidence],
                              leaf_skill='root/correctness=ergora-security-review', extra_args=['--max-concurrency', '2'])
    assert plan.config['mode'] == 'text-only' and not plan.config['project_skills'] and not plan.config['auto_accept']
    assert plan.config['budget'] == {'max_concurrency': 2} and plan.evidence_files == (evidence,)
    assert plan.config['leaf_skills'] == {'root/correctness': 'ergora-security-review'}
    preview = _cli(capsys, '--home', str(state.root), 'prim', 'gate', 'plan', 'demo-proj', '--goal', 'Review', '--json')
    assert preview['config']['workflow'] == 'engineering-review'
    assert not (state.root / 'autopilot').exists()
    with pytest.raises(ValueError, match='reviewer-only'):
        prepare_blind_gate(state.root, 'demo-proj', goal='Review', workflow='dev-loop')
    with pytest.raises(ValueError, match='Unsupported'):
        prepare_blind_gate(state.root, 'demo-proj', goal='Review', extra_args=['--mode', 'task-mcp'])
    with pytest.raises(ValueError, match='existing Agent'):
        prepare_blind_gate(state.root, 'demo-proj', goal='Review', leaf_skill='root/fake=ergora-security-review')
    with pytest.raises((ValueError, OSError)):
        prepare_blind_gate(state.root, 'demo-proj', goal='Review', evidence_files=[repo / 'missing'])
    with pytest.raises(ValueError, match='32 files'):
        prepare_blind_gate(state.root, 'demo-proj', goal='Review', evidence_files=[evidence] * 33)
    evidence.write_bytes(b'x' * (engine.MAX_CONTEXT_FILE_BYTES + 1))
    with pytest.raises(ValueError, match='text-only'):
        prepare_blind_gate(state.root, 'demo-proj', goal='Review', evidence_files=[evidence])


@pytest.mark.skipif(sys.platform != 'linux', reason='Native reviewer admission requires Linux')
def test_gate_real_isolated_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                     capsys: pytest.CaptureFixture[str]) -> None:
    state, repo = make_project(tmp_path, notes='Only this measurement: 125ms')
    (repo / 'private.txt').write_text('Unselected narrative')
    # Substitute only the external inference executable, not the host admission, launch or receipt machinery.
    monkeypatch.setenv('PATH', str(tmp_path) + os.pathsep + os.defpath)
    reply = {'summary': 'Reviewed', 'decision': 'approve', 'artifacts': CLEAN_REVIEW}
    write_stub_cli(tmp_path, 'codex', f'''import json, pathlib, sys
prompt = sys.stdin.read()
assert 'Only this measurement: 125ms' in prompt and 'Unselected narrative' not in prompt
assert not pathlib.Path('private.txt').exists()
pathlib.Path(sys.argv[sys.argv.index('--output-last-message') + 1]).write_text(json.dumps({reply!r}))
print(json.dumps({{'type': 'turn.completed'}}))
''')
    options = ['--review-backend', 'codex', '--review-model', 'gpt-6.3-astra', '--review-effort', 'xhigh']
    evidence = repo / 'notes.md'
    result = run_blind_gate(state.root, 'demo-proj', goal='Review the measurement', evidence_files=[evidence],
                            extra_args=options)
    assert result.verdict == 'all_approved' and result.status == 'awaiting_acceptance'
    assert result.pending_decision and result.pending_decision['kind'] == 'final_acceptance'
    assert result.artifact_paths and all(path.is_dir() for path in result.artifact_paths)
    run = engine.inspect_run(state, result.run_id)
    assert run['acceptance_report']['all_reviews_approved'] and len(run['acceptance_report']['review_verdicts']) == 4
    write_stub_cli(tmp_path, 'codex', 'raise SystemExit(1)')
    failed = _cli(capsys, '--home', str(state.root), 'prim', 'gate', 'run', 'demo-proj', '--goal', 'Review again',
                  '--json', '--evidence-file', str(evidence), '--extra-args', *options, code=1)
    assert failed['run_id'] != result.run_id and failed['verdict'] == 'incomplete'
