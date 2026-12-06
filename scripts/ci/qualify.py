"""Index qualification evidence or run all configured groups against one installed wheel."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import venv
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from build_wheel import PROVENANCE, ROOT, build_wheel, git_output, sha256_file, wheel_binding

RUN_FILES = ('request.json', 'result.json', 'phases.jsonl', 'junit.xml', 'stdout.txt', 'skip-summary.json')
INSTALL_EXTRAS = 'dev,web,task-mcp'
REQUIRED_FILES = ('tests/test_windows.py', 'tests/test_kernel_safety_matrix.py', 'tests/test_repo_governance.py')
GROUPS_FILE = Path(__file__).with_name('linux-groups.json')


def _read_object(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_object(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + '\n', encoding='utf-8')


class Bundle:
    def __init__(self, output: Path, git_sha: str, provenance: Path):
        self.output = output
        self.artifacts: dict[str, dict] = {}
        self.binding = self._wheel(git_sha, provenance)
        self.record = {
            'git_sha': git_sha, 'wheel': self.binding,
            'wheel_status': 'verified' if self.binding else 'unverified' if provenance.is_file() else 'pending',
            'artifacts': self.artifacts, 'runs': [],
        }

    def add(self, path: Path) -> str:
        try:
            relative = Path(os.path.relpath(path, self.output)).as_posix()
        except ValueError:  # Evidence and output may reside on different Windows volumes.
            relative = path.as_posix()
        if path.is_file():
            self.artifacts[relative] = {'status': 'present', 'sha256': sha256_file(path), 'size': path.stat().st_size}
        else:
            self.artifacts[relative] = {'status': 'pending'}
        return relative

    def _wheel(self, git_sha: str, provenance: Path) -> dict[str, str] | None:
        self.add(provenance)
        filename = _read_object(provenance).get('wheel_filename')
        if not isinstance(filename, str) or Path(filename).name != filename or not filename.endswith('.whl'):
            return None
        wheel = provenance.with_name(filename)
        self.add(wheel)
        try:
            return wheel_binding(wheel, provenance, git_sha)
        except (OSError, ValueError):
            return None

    def add_run(self, directory: Path) -> str:
        files = {directory / name for name in RUN_FILES}
        files.update(path for path in directory.rglob('*') if path.is_file())
        artifacts = [self.add(path) for path in sorted(files)]
        request = _read_object(directory / 'request.json')
        result = _read_object(directory / 'result.json')
        returncode = result.get('returncode')
        bound = self.binding is not None and request.get('candidate') == self.binding
        complete = all(self.artifacts[path]['status'] == 'present' for path in artifacts)
        status = 'unverified'
        if type(returncode) is int and returncode != 0:
            status = 'failed'
        elif not complete:
            status = 'pending'
        elif bound and request.get('source_clean') is True and type(returncode) is int:
            status = 'collected' if request.get('collect_only') else 'passed'
        self.record['runs'].append({
            'directory': directory.name, 'status': status, 'returncode': returncode,
            'selection': {key: request[key] for key in ('group', 'shards', 'shard', 'collect_only', 'smoke', 'required_test')
                          if key in request},
            'candidate_bound': bound, 'artifacts': artifacts,
        })
        return status

    def write(self) -> None:
        self.output.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.output) as directory:
            index = Path(directory) / 'qualification-bundle.json'
            _write_object(index, self.record)
            index.replace(self.output / index.name)


def _collected(directory: Path) -> list[str] | None:
    try:
        rows = [json.loads(line) for line in (directory / 'phases.jsonl').read_text(encoding='utf-8').splitlines()]
    except (OSError, ValueError):
        return None
    selections = [row.get('nodeids') for row in rows if isinstance(row, dict) and row.get('event') == 'collected']
    if len(selections) == 1 and isinstance(selections[0], list) and all(isinstance(node, str) for node in selections[0]):
        return selections[0]
    return None


def _coverage(baseline: Path, groups: list[Path]) -> dict:
    expected = _collected(baseline)
    selected = [_collected(group) for group in groups]
    if expected is None or any(nodes is None for nodes in selected):
        return {'status': 'unverified', 'group_counts': [len(nodes) if nodes is not None else None for nodes in selected]}
    observed = Counter(node for nodes in selected if nodes is not None for node in nodes)
    expected_counts = Counter(expected)
    files = {node.split('::', 1)[0] for node in observed}
    missing_required = sorted(set(REQUIRED_FILES) - files)
    complete = bool(expected) and expected_counts == observed and len(expected_counts) == len(expected) and not missing_required
    return {
        'status': 'verified' if complete else 'failed',
        'baseline_count': len(expected),
        'group_counts': [len(nodes) for nodes in selected if nodes is not None],
        'union_count': len(observed),
        'overlapping_nodeids': sorted(node for node, count in observed.items() if count > 1),
        'missing_nodeids': sorted(expected_counts.keys() - observed.keys()),
        'unexpected_nodeids': sorted(observed.keys() - expected_counts.keys()),
        'missing_required_files': missing_required,
    }


def _environment(directory: Path, python: Path) -> dict[str, str]:
    environment = dict(os.environ, PATH=str(python.parent) + os.pathsep + os.environ.get('PATH', ''),
                       ERGORA_HOME=str(directory / 'ergora'), XDG_DATA_HOME=str(directory / 'xdg'),
                       LOCALAPPDATA=str(directory / 'local'), PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
    for name in ('PYTHONPATH', 'PYTHONHOME', 'PYTEST_ADDOPTS', 'PYTEST_PLUGINS'):
        environment.pop(name, None)
    return environment


def _execute(command: list[str], environment: dict[str, str], log: Path) -> int:
    with log.open('x', encoding='utf-8') as stream:
        return subprocess.run(command, cwd=ROOT, env=environment, stdout=stream,
                              stderr=subprocess.STDOUT, check=False).returncode


def _install(output: Path, temporary: Path, git_sha: str, supplied: Path | None) -> tuple[Path, Path]:
    wheel_dir = output / 'wheel'
    if supplied is None:
        wheel = build_wheel(wheel_dir)
    else:
        supplied = supplied.absolute()
        provenance = supplied.with_name(PROVENANCE)
        wheel_binding(supplied, provenance, git_sha)
        wheel_dir.mkdir()
        wheel = wheel_dir / supplied.name
        shutil.copyfile(supplied, wheel)
        shutil.copyfile(provenance, wheel_dir / PROVENANCE)
        wheel_binding(wheel, wheel_dir / PROVENANCE, git_sha)
    venv.create(temporary, with_pip=True)
    python = temporary / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    environment = _environment(temporary, python)
    command = [str(python), '-m', 'pip', 'install', f'{wheel}[{INSTALL_EXTRAS}]', 'temporalio==1.34.0']
    if _execute(command, environment, output / 'install.txt'):
        raise ValueError('Wheel installation failed; see install.txt')
    return python, wheel


def _run_processes(python: Path, wheel: Path, output: Path, groups: list[Path], workers: int) -> dict[str, int]:
    baseline, *group_dirs = groups
    script = str(Path(__file__).with_name('run.py'))
    jobs = {
        baseline.name: [script, '--output', str(baseline), '--group', 'all', '--collect-only'],
        **{directory.name: [script, '--output', str(directory), '--group', str(index)]
           for index, directory in enumerate(group_dirs)},
        'ruff': ['-m', 'ruff', 'check', 'src/ergora', 'tests', 'scripts/ci'],
        'pyright': [
            '-c',
            'import subprocess, sys; sys.path.insert(0, "tests"); import test_repo_governance as g; '
            'raise SystemExit(subprocess.call([sys.executable, "-m", "pyright", "--pythonpath", sys.executable, '
            '*g.PYRIGHT_CLEAN_TARGETS, "scripts/ci"]))',
        ],
    }

    def launch(name, command):
        environment = _environment(output / 'state' / name, python)
        environment['ERGORA_CI_WHEEL'] = str(wheel)
        print(f'Starting {name}', flush=True)
        status = _execute([str(python), *command], environment, output / f'{name}.log')
        print(f'{name} exited with {status}', flush=True)
        return status

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {name: executor.submit(launch, name, command) for name, command in jobs.items()}
        try:
            return {name: future.result() for name, future in futures.items()}
        finally:
            for future in futures.values():
                future.cancel()


def _run_local(output: Path, supplied: Path | None, workers: int) -> int:
    git_sha = git_output('rev-parse', 'HEAD')
    count = len(json.loads(GROUPS_FILE.read_text(encoding='utf-8'))['linux_groups'])
    baseline = output / 'collection'
    groups = [output / f'group-{index}' for index in range(count)]
    output.mkdir(parents=True)
    statuses: dict[str, int] = {}
    setup = 'failed'
    try:
        with tempfile.TemporaryDirectory(prefix='ergora-qualification-') as directory:
            python, wheel = _install(output, Path(directory), git_sha, supplied)
            setup = 'installed'
            statuses = _run_processes(python, wheel, output, [baseline, *groups], workers)
    finally:
        bundle = Bundle(output, git_sha, output / 'wheel' / PROVENANCE)
        run_statuses = [bundle.add_run(directory) for directory in [baseline, *groups]]
        coverage = _coverage(baseline, groups) if statuses.get(baseline.name) == 0 else {'status': 'unverified'}
        bundle.record.update(
            setup={'status': setup, 'log': bundle.add(output / 'install.txt')},
            collection_coverage=coverage,
            launcher_logs={directory.name: bundle.add(output / f'{directory.name}.log') for directory in [baseline, *groups]},
            checks={name: {'returncode': statuses.get(name), 'log': bundle.add(output / f'{name}.log')}
                    for name in ('ruff', 'pyright')},
        )
        bundle.write()
    return int(run_statuses != ['collected', *(['passed'] * count)] or coverage['status'] != 'verified'
               or any(statuses.get(name) != 0 for name in ('ruff', 'pyright')))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='mode', required=True)
    assemble = commands.add_parser('assemble', help='Index evidence from existing CI result directories')
    assemble.add_argument('--outdir', type=Path, required=True)
    assemble.add_argument('--git-sha', required=True, help='Full Git commit hash of the candidate')
    assemble.add_argument('--provenance', type=Path, required=True, help='Manifest alongside the exact wheel')
    assemble.add_argument('--results', type=Path, nargs='*', default=[], help='Directories produced by run.py')
    assemble.add_argument('--ci-run-id')
    assemble.add_argument('--ci-status')
    local = commands.add_parser('run-local', help='Build or install one wheel and run all configured groups')
    local.add_argument('--outdir', type=Path, required=True, help='Fresh directory for qualification evidence')
    local.add_argument('--wheel', type=Path, help='Wheel with matching provenance alongside it')
    local.add_argument('--workers', type=int, default=4)
    options = parser.parse_args()
    if options.mode == 'run-local':
        if options.workers < 1:
            parser.error('--workers must be positive')
        return _run_local(options.outdir.resolve(), options.wheel, options.workers)
    if not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', options.git_sha):
        parser.error('--git-sha must be a full Git commit hash')
    bundle = Bundle(options.outdir.resolve(), options.git_sha, options.provenance.resolve())
    for directory in options.results:
        bundle.add_run(directory.resolve())
    bundle.record['hosted_ci'] = {
        'run_id': options.ci_run_id, 'status': options.ci_status,
        'evidence': 'reported' if options.ci_run_id and options.ci_status else 'pending',
    }
    bundle.write()
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(error, file=sys.stderr)
        raise SystemExit(1) from error
