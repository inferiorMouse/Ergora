"""Check or update bundled definition pins against an immutable preset tree."""

import argparse
import difflib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter
from contextlib import suppress
from graphlib import TopologicalSorter
from pathlib import Path
from urllib.parse import unquote, urlsplit

from ergora.definitions import bundles, skills, workflows
from ergora.identity import sha256_bytes
from ergora.storage.assets import digest_tree, is_link, write_atomic_bytes

REPO = Path(__file__).resolve().parents[2]
PRESETS = Path('src/ergora/data/presets')
Key = tuple[str, str]


def check_skill_files(directory: Path, body: str) -> None:
    links = re.findall(r'\]\(\s*(<[^>]+>|[^\s)]+)|^\s*\[[^\]]+\]:\s*(\S+)', body, re.M)
    targets = {link or reference for link, reference in links}
    targets.update(re.findall(r'(?<![\w/])((?:assets|references|scripts)/[\w./-]+\.[\w-]+)', body))
    for span in re.findall(r'`([^`\n]+)`', body):
        targets.update(re.findall(r'(?:^|\s)((?:[\w.-]+/)+[\w.-]+\.[\w-]+)(?=\s|$)', span))
        if re.fullmatch(r'[\w.-]+\.(?:md|txt|csv|json|yaml|yml|py|sh)', span):
            targets.add(span)
    for target in sorted(targets):
        url = urlsplit(target.strip('<>'))
        if url.scheme or url.netloc or not url.path:
            continue
        relative = unquote(url.path).removeprefix('./')
        path = bundles.relative_path(relative)
        if not (directory / path).is_file():
            raise ValueError(f'{directory.name}: missing Skill file {relative}')


def _read_skill_text(path: Path) -> str:
    raw = path.read_bytes()
    if b'\r' in raw or not raw.endswith(b'\n'):
        raise ValueError(f'{path}: require LF only and a trailing newline')
    return raw.decode('utf-8')


def _diagnostic(message: str) -> None:
    if sys.stderr is None:
        return
    # A buffered write to a closed pipe can be retried at interpreter shutdown and change the exit code.
    with suppress(OSError, ValueError):
        try:
            fd = sys.stderr.fileno()
        except (AttributeError, io.UnsupportedOperation):
            print(message, file=sys.stderr)
        else:
            os.write(fd, (message + '\n').encode('utf-8', errors='backslashreplace'))


_PROMPT_AUDIT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('uppercase_booster', re.compile(r'\b(?:IMPORTANT|CRITICAL|MUST|NEVER|ALWAYS)\b')),
    ('verification_ritual', re.compile(r'\b(?:double[- ]check|extra careful|re-read (?:everything|all))\b', re.IGNORECASE)),
    ('reasoning_scaffold', re.compile(r'<(?:brainstorm|thinking)>|\b(?:think out loud|step-by-step reasoning)\b', re.IGNORECASE)),
)


def _advisory_prompt_audit(body: str) -> list[str]:
    return [label for label, pattern in _PROMPT_AUDIT_PATTERNS if pattern.search(body)]


def check_skills(root: Path, *, diagnostics: bool) -> None:
    paragraphs: Counter[str] = Counter()
    total_bytes = 0
    for path in sorted(root.rglob('SKILL.md')):
        text = _read_skill_text(path)
        meta = skills.metadata(path.parent)
        if meta['name'] != path.parent.name or not meta['description'].strip():
            raise ValueError(f'{path}: invalid Skill name or description')
        for rel in meta.get('optional_references', ()):
            _read_skill_text(path.parent / rel)
        body = text.split('\n---\n', 1)[1]
        check_skill_files(path.parent, body)
        size = len(text.encode())
        counts = Counter(p.strip() for p in re.split(r'\n[ \t]*\n', body) if p.strip())
        repeats = counts.total() - len(counts)
        if size > 10 * 1024 or repeats:
            _diagnostic(f'[ADVISORY] {path.relative_to(root)} bytes={size} repeated_paragraphs={repeats}')
        if hits := _advisory_prompt_audit(body):
            _diagnostic(f'[ADVISORY] {path.relative_to(root)} prompt_audit={",".join(hits)}')
        if diagnostics:
            total_bytes += size
            paragraphs.update(counts)
    if diagnostics:
        _diagnostic(json.dumps({
            'skill_bytes': total_bytes,
            'repeated_paragraph_bytes': sum((count - 1) * len(p.encode()) for p, count in paragraphs.items()),
        }))


def committed_presets(destination: Path, ref: str = 'HEAD') -> Path:
    archive = subprocess.run(
        ['git', '-c', 'core.autocrlf=false', '-c', 'tar.umask=0000', 'archive', '--format=tar', '--', f'{ref}:{PRESETS.as_posix()}'],
        cwd=REPO, capture_output=True, check=False,
    )
    if archive.returncode:
        raise ValueError(f'Cannot read committed presets (use --baseline with a release tree): {archive.stderr.decode()}')
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tree:
        tree.extractall(destination, filter='data')
    return destination


def catalog_at(root: Path) -> dict:
    document = bundles.read_json(root / 'presets.json')
    if type(document['schema_version']) is not int or document['schema_version'] != 1:
        raise ValueError('Unsupported bundled preset catalog version')
    return document


def manifests(root: Path) -> dict[Key, Path]:
    return {(kind, directory.name): directory / f'{kind}.json'
            for kind in ('agent', 'workflow') for directory in sorted((root / f'{kind}s').iterdir())}


def save_json(path: Path, document: dict) -> None:
    if bundles.read_json(path) != document:
        path.write_bytes((json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8'))


def resource_pins(directory: Path, resources: list[dict], shared: dict[str, str]) -> None:
    for resource in resources:
        relative = bundles.relative_path(resource['path'])
        if resource['kind'] != 'skill':
            resource['sha256'] = sha256_bytes((directory / relative).read_bytes())
        elif relative.parent == Path('skills') and relative.name in shared:
            resource['digest'] = shared[relative.name]
        else:
            resource['digest'] = digest_tree(directory / relative)[0]


def shared_pins(root: Path) -> dict[str, str]:
    pins = {}
    for name, directory in bundles.shared_skill_sources(root / 'skills').items():
        if skills.metadata(directory)['name'] != name:
            raise ValueError(f'Shared Skill directory differs from its frontmatter name: {name}')
        pins[name] = digest_tree(directory)[0]
    return pins


def dependencies(document: dict) -> list[dict]:
    return [node['ref'] for node in document.get('nodes', []) if 'ref' in node]


def key(ref: dict) -> Key:
    return ref['kind'], ref['id']


def versioned_reference(root: Path, bundle: Key, old: dict | None) -> dict:
    ref = workflows.preset_reference(root, *bundle)
    if old is None or ref == old:
        return ref
    version = tuple(map(int, ref['version'].split('.')))
    previous = tuple(map(int, old['version'].split('.')))
    if version < previous:
        raise ValueError(f"{bundle[1]} version {ref['version']} precedes released {old['version']}")
    if version == previous:
        path = root / f'{bundle[0]}s' / bundle[1] / f'{bundle[0]}.json'
        document = bundles.read_json(path)
        major, minor, patch = version
        document['version'] = f'{major}.{minor}.{patch + 1}'
        save_json(path, document)
        ref = workflows.preset_reference(root, *bundle)
    return ref


def sync_definitions(root: Path, released: dict[Key, dict]) -> dict[Key, dict]:
    paths = manifests(root)
    docs = {bundle: bundles.read_json(path) for bundle, path in paths.items()}
    order = TopologicalSorter({bundle: [key(ref) for ref in dependencies(doc)] for bundle, doc in docs.items()})
    shared = shared_pins(root)
    refs = {}
    for bundle in order.static_order():
        if bundle not in paths:
            raise ValueError(f'Unknown bundled reference: {bundle}')
        path, document = paths[bundle], docs[bundle]
        resource_pins(path.parent, document['resources'], shared)
        for node in document.get('nodes', ()):
            if 'resources' in node:
                resource_pins(path.parent, node['resources'], shared)
        for dependency in dependencies(document):
            dependency.update(refs[key(dependency)])
        save_json(path, document)
        refs[bundle] = versioned_reference(root, bundle, released.get(bundle))
    return refs


def closure(entry: dict, refs: dict[Key, dict]) -> str:
    return workflows.preset_bundle_sha256({kind + 's': [refs[kind, name] for name in entry[kind + 's']]
                                          for kind in ('agent', 'workflow')})


def order_selectors(root: Path, name: str, entry: dict, refs: dict[Key, dict]) -> None:
    selected = {(kind, selector) for kind in ('agent', 'workflow') for selector in entry[kind + 's']}
    available = {('agent', selector) for selector in entry['agents']}
    needs_sort = False
    for selector in entry['workflows']:
        directory = bundles.relative_path(selector)
        document = bundles.read_json(root / 'workflows' / directory / 'workflow.json')
        required = {key(ref) for ref in dependencies(document)}
        if required - selected:
            raise ValueError(f'Preset {name} omits dependencies of {selector}: {sorted(required - selected)}')
        needs_sort |= not required <= available
        available.add(('workflow', selector))
    if needs_sort:
        rank = {bundle: i for i, bundle in enumerate(refs)}
        entry['workflows'].sort(key=lambda selector: rank['workflow', selector])


def sync_catalog(root: Path, refs: dict[Key, dict], baseline: Path, released: dict[Key, dict]) -> None:
    document = catalog_at(root)
    originals = {item['root']: item for item in catalog_at(baseline)['presets'].values()}
    for name, entry in document['presets'].items():
        order_selectors(root, name, entry, refs)
        definition = bundles.read_json(root / 'workflows' / bundles.relative_path(entry['root']) / 'workflow.json')
        if 'trial_roles' in definition:
            entry['trial_roles'] = definition['trial_roles']
        else:
            entry.pop('trial_roles', None)
        entry['bundle_sha256'] = closure(entry, refs)
        key = 'workflow', entry['root']
        old = originals.get(entry['root'])
        if old and refs[key] == released[key] and entry.get('leaf_projections') != old.get('leaf_projections'):
            raise ValueError('Changing leaf_projections for a released root requires a new workflow version')
    workflows.inspect_preset_catalog(root, document['presets'])
    save_json(root / 'presets.json', document)


def report_changes(root: Path, staged: Path, originals: dict[Path, bytes], *, write: bool) -> int:
    changes = []
    for path, before in originals.items():
        relative = path.relative_to(staged)
        target = root / relative
        if target.read_bytes() != before:
            raise ValueError(f'{relative} changed during synchronization. Rerun on the current tree.')
        after = path.read_bytes()
        if before != after:
            name = relative.as_posix()
            print(''.join(difflib.unified_diff(before.decode().splitlines(True), after.decode().splitlines(True),
                                               fromfile=name, tofile=name, n=0)), end='')
            changes.append((target, after))
    if write:
        for target, after in changes:
            write_atomic_bytes(target, after, mode=stat.S_IMODE(target.stat().st_mode))
    print(f'{len(changes)} preset file(s) {"updated" if write else "out of sync"}.')
    return int(bool(changes) and not write)


def sync(root: Path, baseline: Path | None, scratch: Path, *, write: bool, diagnostics: bool) -> int:
    baseline = baseline or committed_presets(scratch / 'committed')
    released = {bundle: workflows.preset_reference(baseline, *bundle) for bundle in manifests(baseline)}
    if is_link(root) or any(is_link(path) for path in root.rglob('*')):
        raise ValueError('Preset sources must be ordinary directories and files')
    staged = Path(shutil.copytree(root, scratch / 'candidate', symlinks=True))
    check_skills(staged, diagnostics=diagnostics)
    originals = {path: path.read_bytes() for path in [*manifests(staged).values(), staged / 'presets.json']}
    refs = sync_definitions(staged, released)
    sync_catalog(staged, refs, baseline, released)
    return report_changes(root, staged, originals, write=write)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--check', action='store_true', help='show stale pins and exit nonzero if any differ')
    action.add_argument('--write', action='store_true', help='update pins and advance changed definitions by one patch')
    parser.add_argument('--diagnostics', action='store_true', help='report Skill bytes and repeated text without changing the verdict')
    parser.add_argument('--base', help='compare Skills and dependent pins against this Git ref with --check')
    parser.add_argument('--root', type=Path, default=REPO / PRESETS, help='preset source directory')
    parser.add_argument('--baseline', type=Path, help='immutable release preset directory (default: Git HEAD)')
    args = parser.parse_args()
    if args.base is not None and (not args.check or not args.base or args.baseline):
        parser.error('use --check --base REF without --baseline')
    try:
        with tempfile.TemporaryDirectory(prefix='preset-sync-') as scratch:
            baseline = committed_presets(Path(scratch) / 'base', args.base) if args.base else args.baseline
            return sync(args.root.resolve(), baseline, Path(scratch).resolve(), write=args.write, diagnostics=args.diagnostics)
    except (KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(2, f'preset sync: {error}\n')


if __name__ == '__main__':
    sys.exit(main())
