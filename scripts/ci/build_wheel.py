"""Build one wheel from a committed source snapshot and record its provenance."""

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROVENANCE = 'wheel-provenance.json'


def git_output(*args: str) -> str:
    return subprocess.check_output(['git', *args], cwd=ROOT, text=True).strip()


def sha256_file(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def wheel_binding(wheel: Path, provenance: Path, git_sha: str) -> dict[str, str]:
    record = json.loads(provenance.read_text(encoding='utf-8'))
    binding = {'git_sha': git_sha, 'wheel_filename': wheel.name, 'wheel_sha256': sha256_file(wheel)}
    if not isinstance(record, dict) or any(record.get(key) != value for key, value in binding.items()):
        raise ValueError('Wheel, provenance, and source revision do not match')
    return binding


def _verify_bundled_presets(wheel: Path) -> None:
    """Fail closed if a built wheel contains shared/embedded bundled Skill collisions."""
    with zipfile.ZipFile(wheel) as archive:
        names = [entry.filename for entry in archive.infolist() if not entry.is_dir()]
    shared_skills: set[str] = set()
    embedded_skills: set[tuple[str, str, str]] = set()
    for name in names:
        parts = name.split('/')
        if len(parts) >= 5 and parts[:4] == ['ergora', 'data', 'presets', 'skills']:
            shared_skills.add(parts[4])
        elif (
            len(parts) >= 7
            and parts[:3] == ['ergora', 'data', 'presets']
            and parts[3] in ('agents', 'workflows')
            and parts[5] == 'skills'
        ):
            embedded_skills.add((parts[3], parts[4], parts[6]))
    collisions = sorted(
        f'{kind}/{owner}/skills/{skill}' for kind, owner, skill in embedded_skills if skill in shared_skills
    )
    if collisions:
        raise ValueError('Wheel contains bundled shared/embedded Skill collisions: ' + ', '.join(collisions))


def _payload(wheel: Path) -> list[dict[str, str | int]]:
    with zipfile.ZipFile(wheel) as archive:
        payload = []
        for entry in sorted(archive.infolist(), key=lambda item: item.filename):
            if not entry.is_dir():
                digest = hashlib.sha256(archive.read(entry)).hexdigest()
                payload.append({'path': entry.filename, 'sha256': digest, 'size': entry.file_size})
        return payload


def _build(directory: Path, git_sha: str, epoch: int) -> Path:
    directory.mkdir()
    source = directory / 'source'
    source.mkdir()
    # Copy Git's original bytes and modes, independent of checkout filters and build leftovers.
    snapshot = directory / 'source.tar'
    subprocess.run(['git', 'archive', '--format=tar', '-o', str(snapshot), git_sha], cwd=ROOT, check=True)
    with tarfile.open(snapshot) as archive:
        archive.extractall(source, filter='data')
    output = directory / 'dist'
    env = dict(os.environ, SOURCE_DATE_EPOCH=str(epoch), PYTHONHASHSEED='0')
    env.pop('PYTHONPATH', None)
    # Use the installed build requirements so the versions recorded are the ones that ran.
    subprocess.run([sys.executable, '-m', 'build', '--wheel', '--no-isolation', '--outdir', str(output)],
                   cwd=source, env=env, check=True)
    wheels = list(output.glob('*.whl'))
    if len(wheels) != 1:
        raise ValueError('Expected one built wheel')
    return wheels[0]


def build_wheel(outdir: Path, *, epoch: int | None = None, verify_reproducible: bool = False) -> Path:
    git_sha = git_output('rev-parse', 'HEAD')
    if epoch is None:
        epoch = int(os.environ.get('SOURCE_DATE_EPOCH') or git_output('show', '-s', '--format=%ct', git_sha))
    if epoch < 0:
        raise ValueError('SOURCE_DATE_EPOCH must be nonnegative')
    toolchain = {name: version(name) for name in ('setuptools', 'wheel', 'build')}
    toolchain.update(python=platform.python_version(), platform=platform.platform())
    with tempfile.TemporaryDirectory(prefix='ergora-wheel-') as temporary:
        directory = Path(temporary)
        wheel = _build(directory / 'first', git_sha, epoch)
        _verify_bundled_presets(wheel)
        digest = sha256_file(wheel)
        if verify_reproducible:
            second = _build(directory / 'second', git_sha, epoch)
            comparison = sha256_file(second)
            if wheel.name != second.name or digest != comparison:
                raise ValueError(f'Independent builds differ: {wheel.name} {digest} vs {second.name} {comparison}')
            print(f'Independent builds matched SHA-256 {digest}', flush=True)
        payload = _payload(wheel)
        record = {'git_sha': git_sha, 'source_date_epoch': epoch, 'wheel_filename': wheel.name,
                  'wheel_sha256': digest, 'entry_count': len(payload), 'payload': payload, 'toolchain': toolchain}
        outdir.mkdir(parents=True, exist_ok=True)
        if any(path.name != wheel.name for path in outdir.glob('*.whl')):
            raise ValueError('Output directory already contains a different wheel')
        result = outdir / wheel.name
        shutil.copyfile(wheel, result)
        (outdir / PROVENANCE).write_text(json.dumps(record, indent=2) + '\n', encoding='utf-8')
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--outdir', type=Path, required=True)
    parser.add_argument('--epoch', type=int, help='Unix timestamp, defaulting to SOURCE_DATE_EPOCH or Git HEAD time')
    parser.add_argument('--verify-reproducible', action='store_true')
    options = parser.parse_args()
    try:
        print(build_wheel(options.outdir, epoch=options.epoch, verify_reproducible=options.verify_reproducible))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
