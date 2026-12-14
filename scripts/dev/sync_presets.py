"""Check or update bundled definition pins against an immutable preset tree."""

import argparse
import difflib
import io
import json
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from graphlib import TopologicalSorter
from pathlib import Path
from urllib.parse import unquote, urlsplit

from ergora.definitions import bundles, skills, workflows
from ergora.identity import canonical_sha256, sha256_bytes
from ergora.storage.assets import digest_tree, is_link, write_atomic_bytes

REPO = Path(__file__).resolve().parents[2]
PRESETS = Path('src/ergora/data/presets')
Key = tuple[str, str]


# Explicit exceptions to the shared (2500) and embedded (4000) defaults.
SKILL_LIMITS = {
    'ergora-mr-compaction': 1800,
    'ergora-dev-implementer': 3200,
    'ergora-dev-reviewer': 4500,
    'ergora-template-forge': 4500,
    'ergora-evidence-report': 4127,
    'ergora-optimization-report': 5114,
    'ergora-training-flow-map': 5370,
    'ergora-measurement-reviewer': 6249,
    'ergora-optimization-executor': 4102,
    'ergora-pretraining-reviewer': 6044,
    'ergora-posttraining-reviewer': 6533,
}


def check_skill_files(directory: Path, body: str) -> None:
    links = re.findall(r'\]\(\s*(<[^>]+>|[^\s)]+)|^\s*\[[^\]]+\]:\s*(\S+)', body, re.M)
    targets = {link or reference for link, reference in links}
    targets.update(re.findall(r'(?<![\w/])((?:assets|references|scripts)/[\w./-]+\.[\w-]+)(?![\w-]| --)', body))
    for target in sorted(targets):
        url = urlsplit(target.strip('<>'))
        if url.scheme or url.netloc or not url.path:
            continue
        relative = unquote(url.path).removeprefix('./')
        if not (directory / bundles.relative_path(relative)).is_file():
            raise ValueError(f'{directory.name}: missing Skill file {relative}')


def skill_paragraphs(path: Path, root: Path, baseline: Path) -> set[str]:
    raw = path.read_bytes()
    name = path.parent.name
    if b'\r' in raw or not raw.endswith(b'\n'):
        raise ValueError(f'{name}: require LF only and a trailing newline')
    text = raw.decode('utf-8')
    meta = skills.parse_metadata(text)
    if meta['name'] != name or not meta['description'].strip():
        raise ValueError(f'{name}: invalid Skill name or description')
    body = text.split('\n---\n', 1)[1]
    if len(raw) >= 1024 and not re.search(r'^#{1,6}[ \t]+\S', body, re.M):
        raise ValueError(f'{name}: missing Markdown heading')
    default = 2500 if path.parent.parent == root / 'skills' else 4000
    limit = SKILL_LIMITS.get(name, default)
    previous = baseline / path.relative_to(root)
    if previous.is_file() and limit > default and name not in {'ergora-dev-reviewer', 'ergora-template-forge'}:
        limit = min(limit, max(default, previous.stat().st_size))
    if len(raw) > limit:
        raise ValueError(f'{name}: {len(raw)} bytes exceeds {limit}')
    check_skill_files(path.parent, body)
    return {p.strip() for p in re.split(r'\n[ \t]*\n', body) if p.strip() and not p.startswith('#')}


def check_skills(root: Path, baseline: Path) -> None:
    paragraphs = {path.parent: skill_paragraphs(path, root, baseline) for path in sorted(root.rglob('SKILL.md'))}
    for manifest in sorted(root.glob('agents/*/agent.json')):
        shared = [root / bundles.relative_path(item['path']) for item in bundles.read_json(manifest)['resources']
                  if item['kind'] == 'skill']
        for local in sorted(manifest.parent.glob('skills/*')):
            for source in shared:
                if source in paragraphs and paragraphs[local] & paragraphs[source]:
                    raise ValueError(f'{local.name}: duplicate paragraph from {source.name}')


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


def sync_coverage_leaves(coverage: dict, refs: dict[Key, dict]) -> None:
    leaves = [*coverage['required_leaves'], *coverage['optional_domain_groups'].values(),
              *(coverage[name] for name in ('probe_leaf', 'design_leaf', 'review_leaf') if coverage[name])]
    for leaf in leaves:
        leaf['agent_version'] = refs['agent', leaf['agent_id']]['version']


def preserve_coverage(entry: dict, old: dict, root: dict, old_root: dict) -> None:
    released_history = old.get('historical_coverage', {})
    history = entry.get('historical_coverage', {})
    if (any(binding not in history.get('bindings', []) for binding in released_history.get('bindings', []))
            or any(history.get('bodies', {}).get(k) != v for k, v in released_history.get('bodies', {}).items())):
        raise ValueError('Released historical coverage bindings and bodies must be preserved')
    if 'coverage' not in old:
        return
    original = old['coverage']
    if old_root == root:
        if entry.get('coverage') != original:
            raise ValueError('Changing coverage for a released root requires a new workflow version')
        return
    digest = canonical_sha256(original)
    history = entry.setdefault('historical_coverage', {'bindings': [], 'bodies': {}})
    binding = {'root': old_root, 'coverage_sha256': digest}
    if binding not in history['bindings']:
        history['bindings'].append(binding)
    history['bodies'].setdefault(digest, original)


def preserve_leaf_projections(entry: dict, old: dict, root: dict, old_root: dict) -> None:
    released_history = old.get('historical_leaf_projections', {})
    history = entry.get('historical_leaf_projections', {})
    if (any(binding not in history.get('bindings', []) for binding in released_history.get('bindings', []))
            or any(history.get('bodies', {}).get(k) != v for k, v in released_history.get('bodies', {}).items())):
        raise ValueError('Released historical leaf_projections bindings and bodies must be preserved')
    if 'leaf_projections' not in old:
        return
    original = dict(sorted(old['leaf_projections'].items()))
    if old_root == root:
        current = entry.get('leaf_projections')
        if not isinstance(current, dict) or dict(sorted(current.items())) != original:
            raise ValueError('Changing leaf_projections for a released root requires a new workflow version')
        return
    digest = canonical_sha256(original)
    history = entry.setdefault('historical_leaf_projections', {'bindings': [], 'bodies': {}})
    binding = {'root': old_root, 'leaf_projections_sha256': digest}
    if binding not in history['bindings']:
        history['bindings'].append(binding)
    history['bodies'].setdefault(digest, original)


def sync_catalog(root: Path, refs: dict[Key, dict], baseline: Path, released: dict[Key, dict]) -> None:
    document = catalog_at(root)
    originals = catalog_at(baseline)['presets']
    by_root = {entry['root']: entry for entry in document['presets'].values()}
    old_by_root = {entry['root']: (old_name, entry) for old_name, entry in originals.items()}
    for name in originals.keys() - document['presets'].keys():
        old = originals[name]
        if {'coverage', 'historical_coverage'} & old.keys() and old['root'] not in by_root:
            raise ValueError(f'Preset {name} is required for released coverage lookup')
        if {'leaf_projections', 'historical_leaf_projections'} & old.keys() and old['root'] not in by_root:
            raise ValueError(f'Preset {name} is required for released leaf_projections lookup')
    for name, entry in document['presets'].items():
        if name in originals:
            old_name, old = name, originals[name]
        else:
            old_name, old = old_by_root.get(entry['root'], (name, {}))
        digest = closure(entry, refs)
        order_selectors(root, name, entry, refs)
        if 'bundle_sha256' in entry or 'bundle_sha256' in old or not old or digest != closure(old, released):
            entry['bundle_sha256'] = digest
        if 'coverage' in entry:
            sync_coverage_leaves(entry['coverage'], refs)
        if {'coverage', 'historical_coverage'} & old.keys():
            preserve_coverage(entry, old, refs['workflow', entry['root']], released['workflow', old['root']])
        if {'leaf_projections', 'historical_leaf_projections'} & old.keys():
            preserve_leaf_projections(entry, old, refs['workflow', entry['root']], released['workflow', old['root']])
        if {'coverage', 'historical_coverage', 'leaf_projections', 'historical_leaf_projections'} & old.keys():
            aliases = list(dict.fromkeys([
                *old.get('historical_preset_ids', ()),
                *entry.get('historical_preset_ids', ()),
                *([old_name] if old_name != name else ()),
            ]))
            if aliases:
                entry['historical_preset_ids'] = aliases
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


def sync(root: Path, baseline: Path | None, scratch: Path, *, write: bool) -> int:
    baseline = baseline or committed_presets(scratch / 'committed')
    released = {bundle: workflows.preset_reference(baseline, *bundle) for bundle in manifests(baseline)}
    if is_link(root) or any(is_link(path) for path in root.rglob('*')):
        raise ValueError('Preset sources must be ordinary directories and files')
    staged = Path(shutil.copytree(root, scratch / 'candidate', symlinks=True))
    check_skills(staged, baseline)
    originals = {path: path.read_bytes() for path in [*manifests(staged).values(), staged / 'presets.json']}
    refs = sync_definitions(staged, released)
    sync_catalog(staged, refs, baseline, released)
    return report_changes(root, staged, originals, write=write)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--check', action='store_true', help='show stale pins and exit nonzero if any differ')
    action.add_argument('--write', action='store_true', help='update pins and advance changed definitions by one patch')
    action.add_argument('--check-changed-skills', action='store_true', help='verify Skill changes and dependent pins against --base')
    parser.add_argument('--base', help='Git ref for --check-changed-skills')
    parser.add_argument('--root', type=Path, default=REPO / PRESETS, help='preset source directory')
    parser.add_argument('--baseline', type=Path, help='immutable release preset directory (default: Git HEAD)')
    args = parser.parse_args()
    if args.check_changed_skills != bool(args.base) or (args.base and args.baseline):
        parser.error('use --check-changed-skills with --base REF and without --baseline')
    try:
        with tempfile.TemporaryDirectory(prefix='preset-sync-') as scratch:
            baseline = committed_presets(Path(scratch) / 'base', args.base) if args.base else args.baseline
            return sync(args.root.resolve(), baseline, Path(scratch).resolve(), write=args.write)
    except (KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(2, f'preset sync: {error}\n')


if __name__ == '__main__':
    sys.exit(main())
