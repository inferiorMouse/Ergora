"""Shipped workflow presets retain exact references and freeze complete resources."""

import json
import os
import shutil
import subprocess
import sys
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from ergora.agents import flow_map, mcp
from ergora.autopilot import _scheduler, specialist_selection
from ergora.configuration.catalog import validate_agent_minimum
from ergora.definitions import agents, skills, workflows
from ergora.development.dags import ReviewDAG
from ergora.improvement import retrospectives
from ergora.interfaces.cli import main
from ergora.storage.assets import canonical_sha256, digest_tree, inventory_tree
from ergora.storage.state import State

_PRESETS_ROOT = workflows._PRESETS
_SPECIALIST_PRESET = 'training-optimization'
_PRESET_BUNDLE_DIGESTS = {
    _SPECIALIST_PRESET: '44fbba81b05114cb6a6bb0154b7664e9b9335f74268dac5cbfbff83b6ab00efc',
    'engineering-review': '745f27bb6dc73a08f1657901db91bd2bdf6da0bd58d0e666bc837d9e4bccdc83',
    'training-flow-map': '8fcc44472e50e6c3a12134fb3a420e02a751d5bc81ab649c7ae7c252c326c506',
    'evidence-report': '1cf391dcfd0a22a56f1fadf9bcb924bb932c0952dc2d22272c6be3cb55ebf694',
    'optimization-report': 'a7a0c2dc172fbc74149ffc509a99da9f5090e0a3d2c37c8cb8bbd761f0b6424f',
    'template-forge': '555e8c53e18296a3ac5b8bc50b58e0451c15674ff0ddea288373fb6c60b86fe3',
    'training-optimization-loop': '0e79b6cc349dccef14533738956c450a10eaf712873093ba075c761be3a17acd',
    'training-optimization-fork': '74d79c588c275b4c10e602e2b4ae5461224dd3c646bcb209e95dc440b406b41d',
    'dev-loop': '9fad0bc3aab1bb7491e5407d7128b1e03632e1ba6abfd7a444c74723046e596c',
    'troubleshoot-loop': 'abbe99a04088ffad328037ca9d8069ac9647868902ac9db39fc8bcabca4c402a',
}
_HISTORICAL_COVERAGE_SHA256 = '47d15f6f3c2f9b0d86700e2b202121bc00e907d556d2308cf2b5a5b14a73d502'
_HISTORICAL_ROOTS = {
    '1.0.0': ('6abb6be7771e81554cf41953d1bec561896c99f1e57957fbe850dbf35c1903c8', _HISTORICAL_COVERAGE_SHA256),
    '1.0.1': ('a8fb6cdf0ea7bd9e590eecc25ec727a3dae7a2c95f7623693e14744463494749', _HISTORICAL_COVERAGE_SHA256),
    '1.0.2': ('209d8a3f29a8c5aa9b6e09debd4b1807d2d5ddb2ad8d8ae01d3e98b8d882bedf',
              '64220e9dbe424520c42069adf9a7ecb8b097a77ddcadeb98ee40cd2a9544fa57'),
    '1.0.3': ('c0e5aee7da0842488ffcf9209cde3e911f349a500a4c9d32efdc3010e11430a6',
              '80dbf840f498948460ce5a72222d8e5d9f9c4d28ddfcbca2937951b201f3988f'),
    '1.0.4': ('b7f4a63f321966d5d22df1cd6a0b5e0a0d3a981b1e26e7cd8bdfc658423746f1',
              'd46abfb7d2e05b0d0c582457eb6fa09126eb4560a93e88f42ab96df4b33144fb'),
    '1.0.5': ('62cdaf3c35c4a04e585525ff841d7233f06856ef275d07f3564b13ca8dd4841d',
              '5fb6ef4b9ba81aab2943e46907eb35d9c349199a5d4eef7fe4bd53c402abf2a4'),
    '1.0.6': ('ca067f14e3137f372b1dc9d970228156ca2735667988260ba8b45fc7cfe5317a',
              '7ed25326d37bd7321e744059e44a40c134e7d477470d2de4c40a7a7d232f3d00'),
    '1.0.7': ('ac6786ab0203a0173bffc84282f7ef9575f2fceb44e2c9535a95b193c303e739',
              '1d66958900a0113608f4ea6bcd4fc6a325e737f74cf480fd1c179292af131bf8'),
    '1.0.8': ('acf2bcc44f5f7eadc33b209d2a0d09a0d666d8741ba751ba916158fec339214e',
              'b5c2ae7d2df07f85235d802c49e92e5f4dfa2fb424bce6c84e1d36be7f1c6751'),
    '1.0.9': ('85096e678fc0fe7feac7a91621c5a74dd8d5da27c2d4d3b60a7b329d7f035e78',
              'fae2619d0a0b178007fbc1dd673202d7d94ee72efe5d88f4a27434ac03029729'),
    '1.0.10': ('408a57c74c0244a8f56d7c0c964999e9c3493c9801ab330a789005c3d38b1de8',
               'c6dbea6993941a2bcf7feeee9d7807273ac60f08e399d46d4dc6c362b2bfd9b9'),
    '1.0.11': ('2858ba1615c72fd93772ef86d645cf24f41a49cff8a5f4283d5ae759e9518405',
               '2e85c2ce636bfd03baea630ff8afca3c429d9e06345017c3f3801d7df0f00bbd'),
    '1.0.12': ('7c2345a54628830de310276042da0e3d0edf0eeda7fd976d9482a942f13e89b0',
               'c72cbd2fea5702f875e1c205d3cd2869826947ef3fc386c33c6787a271ff1084'),
    '1.0.13': ('356219e7144ac5b3f4ff8a4ffd1919629b64454432588f1c3bdb90989e0601da',
               '5e739be80e0b1828b8f358d0d4bcc0b01ba0c5c0e99590d8f58bc1b76b272f16'),
    '1.0.14': ('246aee2c99e9946d6ccec824066b29e5986af9b89d93bc5d29582cff91e7ceee',
               '87f891209e146e6a91c3b88dd0e1f56a0b7964e06f06f090dfa7ba8f10b58e55'),
}
_REPORT_SKILL = 'ergora-evidence-report'
_REPORT_SKILL_DIGEST = '833bb2f2c9f410baeacd06569862f82dc47e41b0e5c035b87ca744ee6835e91f'
_FORGE_ROOT = 'ergora-template-forge'
_FORGE_METHOD = f'skills/{_FORGE_ROOT}/SKILL.md'
_AUTHOR = 'author-and-pack'
_AUDITOR = 'adversarial-stress-auditor'


def _manifest(state: State, ref: dict, destination: Path) -> Path:
    definition = workflows.get(state, ref['id'], ref['version'])['definition']
    grant = {'schema_version': 1, 'permissions': definition['permissions'], 'limits': definition['limits']}
    return Path(workflows.prepare_manifest(state.root, ref['id'], ref['version'], grant, destination)['path'])


def _definition_libraries(state: State) -> tuple[Path, Path]:
    return state.root / 'agent-definitions', state.root / 'workflow-definitions'


def _remove_definition_libraries(state: State) -> None:
    for library in _definition_libraries(state):
        shutil.rmtree(library)


def test_catalog_contains_exact_release_bundles_and_installs_idempotently(tmp_path):
    state = State(tmp_path / 'state')
    listed = workflows.presets_by_id()
    assert listed.keys() == _PRESET_BUNDLE_DIGESTS.keys()
    assert listed["training-optimization"]["revise_from"] == "root/design/synthesize"
    recipes = [workflows.install_preset(state, name) for name in listed]
    for recipe in recipes:
        name = recipe['id']
        assert recipe['execution_authorized'] is False
        assert recipe['root'] == listed[name]['root']
        refs = {kind: sorted(recipe[kind], key=lambda ref: ref['id']) for kind in ('agents', 'workflows')}
        assert canonical_sha256(refs) == _PRESET_BUNDLE_DIGESTS[name]
        assert workflows.install_preset(state, name) == recipe
    for kind, count in (('agent', 21), ('workflow', 14)):
        published = {ref['id'] for recipe in recipes for ref in recipe[f'{kind}s']}
        root = _PRESETS_ROOT / f'{kind}s'
        assert len(published) == count
        assert {path.name for path in root.iterdir() if path.is_dir()} == published
        assert set(root.rglob(f'{kind}.json')) == {root / name / f'{kind}.json' for name in published}


def _sync_presets(mode, *args, expected=0):
    script = Path(__file__).resolve().parents[1] / 'scripts' / 'dev' / 'sync_presets.py'
    result = subprocess.run([sys.executable, script, mode, *args], capture_output=True, text=True, check=False)
    assert result.returncode == expected, result.stdout + result.stderr
    return result.stdout + result.stderr


def _preset_bytes(root):
    return {path.relative_to(root): path.read_bytes() for path in root.rglob('*') if path.is_file()}


def test_preset_sync_checks_the_shipped_tree():
    assert _sync_presets('--check') == '0 preset file(s) out of sync.\n'


def test_sync_shared_skill_advances_the_closure_and_preserves_released_installs(tmp_path, monkeypatch):
    tree = Path(shutil.copytree(_PRESETS_ROOT, tmp_path / 'presets'))
    args = ('--root', tree, '--baseline', _PRESETS_ROOT)
    shipped = _preset_bytes(tree)
    assert _sync_presets('--write', *args) == '0 preset file(s) updated.\n'
    assert _preset_bytes(tree) == shipped

    state = State(tmp_path / 'state')
    old = {name: workflows.install_preset(state, name) for name in _PRESET_BUNDLE_DIGESTS}
    original = old[_SPECIALIST_PRESET]
    old_coverage = workflows.preset_coverage(_SPECIALIST_PRESET)
    leaf = tree / 'skills' / 'ergora-optimization-evidence' / 'SKILL.md'
    leaf.write_bytes(leaf.read_bytes() + b'\nReport the original evidence source.\n')
    dirty = _preset_bytes(tree)
    report = _sync_presets('--check', *args, expected=1)
    affected = {
        Path(kind) / ref['id'] / filename
        for preset_name in (_SPECIALIST_PRESET, 'training-optimization-loop', 'training-optimization-fork')
        for kind, filename in [('agents', 'agent.json'), ('workflows', 'workflow.json')]
        for ref in old[preset_name][kind]
        if ref['id'] not in ('ergora-optimization-executor', 'ergora-blind-optimization-proposer')
    }
    affected.add(Path('presets.json'))
    assert all(path.as_posix() in report for path in affected)
    assert _preset_bytes(tree) == dirty
    _sync_presets('--write', *args)
    synced = _preset_bytes(tree)
    assert {path for path in synced if synced[path] != dirty[path]} == affected
    _sync_presets('--check', *args)
    assert _sync_presets('--write', *args) == '0 preset file(s) updated.\n'
    assert _preset_bytes(tree) == synced

    monkeypatch.setattr(workflows, '_PRESETS', tree)
    listed = workflows.presets_by_id()
    assert listed.keys() == old.keys()
    for name, entry in listed.items():
        current = workflows.install_preset(state, name)
        assert current['root'] == entry['root']
        if name not in (_SPECIALIST_PRESET, 'training-optimization-loop', 'training-optimization-fork'):
            assert current == old[name]
    new = workflows.install_preset(state, _SPECIALIST_PRESET)
    for kind in ('agents', 'workflows'):
        for before, after in zip(original[kind], new[kind], strict=True):
            assert before['id'] == after['id'] and before['digest'] != after['digest']
            major, minor, patch = before['version'].split('.')
            assert after['version'] == f'{major}.{minor}.{int(patch) + 1}'
    for index, root in enumerate((original['root'], new['root'])):
        _manifest(state, root, tmp_path / f'manifest-{index}')
    assert workflows.preset_coverage_for_root(
        original['root'], preset_id=_SPECIALIST_PRESET, include_historical=True,
    ) == old_coverage
    assert workflows.preset_coverage_for_root(new['root']) != old_coverage

    old_fork = old['training-optimization-fork']
    new_fork = workflows.install_preset(state, 'training-optimization-fork')
    expected_fork_projections = {
        'root/calibrate': 'lead_calibration',
        'root/propose': 'blind_problem_brief',
        'root/review': 'reviewer_factual_manifest',
    }
    assert old_fork['root']['version'] == '1.0.8'
    assert new_fork['root']['version'] == '1.0.9'
    assert workflows.preset_leaf_projections_for_root(old_fork['root']) is None
    assert workflows.preset_leaf_projections_for_root(
        old_fork['root'], include_historical=True,
    ) == expected_fork_projections
    assert workflows.preset_leaf_projections_for_root(new_fork['root']) == expected_fork_projections
    fork_hist = json.loads((tree / 'presets.json').read_bytes())['presets']['training-optimization-fork'][
        'historical_leaf_projections'
    ]
    assert fork_hist['bindings'][-1] == {
        'root': old_fork['root'],
        'leaf_projections_sha256': canonical_sha256(expected_fork_projections),
    }
    assert len(fork_hist['bindings']) == 9
    assert fork_hist['bodies'] == {canonical_sha256(expected_fork_projections): expected_fork_projections}


def test_sync_repairs_a_stale_catalog_and_recomputes_a_prompt_pin(tmp_path, monkeypatch):
    tree = Path(shutil.copytree(_PRESETS_ROOT, tmp_path / 'presets'))
    args = ('--root', tree, '--baseline', _PRESETS_ROOT)
    catalog_path = tree / 'presets.json'
    catalog = json.loads(catalog_path.read_bytes())
    catalog['presets']['engineering-review']['bundle_sha256'] = '0' * 64
    specialists = catalog['presets'][_SPECIALIST_PRESET]
    specialists['workflows'].remove(specialists['root'])
    specialists['workflows'].insert(0, specialists['root'])
    catalog_path.write_text(json.dumps(catalog, indent=2) + '\n', encoding='utf-8')
    directory = tree / 'agents' / 'ergora-training-flow-analyst'
    prompt = directory / 'instructions.md'
    prompt.write_bytes(prompt.read_bytes() + b'\nInclude file names.\n')
    report = _sync_presets('--check', *args, expected=1)
    assert 'agent.json' in report and 'workflow.json' in report and 'presets.json' in report
    _sync_presets('--write', *args)
    _sync_presets('--check', *args)
    definition = json.loads((directory / 'agent.json').read_bytes())
    pin, = (r['sha256'] for r in definition['resources'] if r['path'] == prompt.name)
    assert pin == sha256(prompt.read_bytes()).hexdigest()
    monkeypatch.setattr(workflows, '_PRESETS', tree)
    catalog = json.loads(catalog_path.read_bytes())['presets']
    assert catalog['engineering-review']['bundle_sha256'] == _PRESET_BUNDLE_DIGESTS['engineering-review']
    state = State(tmp_path / 'state')
    assert workflows.install_preset(state, _SPECIALIST_PRESET)['root']['id'] == specialists['root']
    flow = workflows.install_preset(state, 'training-flow-map')
    assert catalog['training-flow-map']['bundle_sha256'] == canonical_sha256({kind: flow[kind] for kind in ('agents', 'workflows')})


@pytest.mark.parametrize('error', ['omits dependencies', 'required for released coverage lookup'])
def test_sync_rejects_incomplete_catalog_before_writing_any_pins(tmp_path, error):
    tree = Path(shutil.copytree(_PRESETS_ROOT, tmp_path / 'presets'))
    manifest = tree / 'presets.json'
    catalog = json.loads(manifest.read_bytes())
    if error == 'omits dependencies':
        catalog['presets']['template-forge']['agents'].pop()
    else:
        del catalog['presets'][_SPECIALIST_PRESET]
    manifest.write_text(json.dumps(catalog), encoding='utf-8')
    prompt = tree / 'agents' / 'ergora-template-author' / 'instructions.md'
    prompt.write_bytes(prompt.read_bytes() + b'\nInclude source files.\n')
    before = _preset_bytes(tree)
    result = _sync_presets('--write', '--root', tree, '--baseline', _PRESETS_ROOT, expected=2)
    assert error in result
    assert _preset_bytes(tree) == before


def test_preset_listing_and_installation_are_offline_cli_operations(tmp_path, capsys):
    home = tmp_path / 'state'
    command = ['--home', str(home), 'workflow']
    assert main([*command, 'presets']) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed == workflows.presets()
    available = sorted(path.name for path in (_PRESETS_ROOT / "skills").iterdir() if (path / "SKILL.md").is_file())
    assert len(available) == 11 and "ergora-security-review" in available
    assert all(item["available_shared_skills"] == available for item in listed)
    assert not home.exists()
    assert main([*command, 'install-preset', _SPECIALIST_PRESET]) == 0
    assert json.loads(capsys.readouterr().out)['runtime'] == 'proposal-leaves'
    assert workflows.definitions(State(home))


def test_preset_with_embedded_skills_does_not_allocate_shared_staging(tmp_path, monkeypatch):
    def unexpected_staging(**_kwargs):
        pytest.fail('The preset uses only embedded Skills')

    monkeypatch.setattr(workflows, 'tempfile', SimpleNamespace(TemporaryDirectory=unexpected_staging))
    state = State(tmp_path / 'state')
    installed = workflows.install_preset(state, 'training-flow-map')
    assert installed['root']['id'] == 'ergora-training-flow-map'


@pytest.mark.parametrize('preset, leaf_path, role', [
    ('training-flow-map', 'root/map', 'performance-analyst'),
    ('evidence-report', 'root/author', 'implementer'),
    ('optimization-report', 'root/author', 'implementer'),
])
def test_readonly_analysis_presets_freeze_complete_material(tmp_path, preset, leaf_path, role):
    state = State(tmp_path / 'state')
    installed = workflows.install_preset(state, preset)
    manifest = _manifest(state, installed['root'], tmp_path / 'manifest')
    _remove_definition_libraries(state)
    graph = workflows.inspect_manifest(manifest, material=True)['composition']
    leaf, = (item for item in graph['instances'] if item['kind'] == 'agent')
    assert leaf['path'] == leaf_path and leaf['role'] == role
    assert not leaf['permissions']['write'] and not leaf['permissions']['shell'] and not leaf['permissions']['network']
    prepared = workflows.prepare_input_from_manifest(
        manifest, leaf_path, b'Analyze the supplied evidence and retain unknown facts.', tmp_path / 'input', 100_000,
    )
    actual = workflows.inspect_input(Path(prepared['path']), material=True)
    assert actual['composition'] == graph
    assert all(resource['text'] in actual['prompt'] for resource in leaf['resources'])
    assert {source['instance'] for resource in leaf['resources'] for source in resource['sources']} == {'root', leaf_path}


def test_installed_flow_map_response_example_validates_with_original_task_identities(tmp_path):
    state = State(tmp_path / "state")
    root = workflows.install_preset(state, "training-flow-map")["root"]
    manifest = _manifest(state, root, tmp_path / "manifest")
    original = {"baseline": {"raw_sha256": "a" * 64}, "source": {"source_sha256": "b" * 64}}
    task = json.dumps(original).encode()
    prepared = workflows.prepare_input_from_manifest(manifest, "root/map", task, tmp_path / "input", 100_000)
    prompt = (Path(prepared["path"]) / "prompt.txt").read_text()
    example = next(line for line in prompt.splitlines() if line.startswith('{"schema_version":1,"kind":"training-flow-map"'))
    response = (example.replace("<baseline.raw_sha256>", original["baseline"]["raw_sha256"])
                .replace("<source.source_sha256>", original["source"]["source_sha256"]))
    digest = sha256(task).hexdigest()
    parsed = flow_map.validate_flow_map_payload(original, {"artifacts": {"response": response}},
                                                expected_task_sha256=digest, producer_task_sha256=digest, producer=root)
    assert parsed["map"] == "<Markdown map>"
    assert "standalone Markdown" in prompt and "commit SHA" in prompt and "omit missing-digest warnings" in prompt
    for incomplete in ({"repo_view": {"commit": "c" * 40}}, {**original, "baseline": {}}, {**original, "source": {}}):
        with pytest.raises(flow_map.FlowMapBlocked):
            flow_map.validate_flow_map_payload(incomplete, {"artifacts": {"response": response}},
                                                expected_task_sha256=digest, producer_task_sha256=digest, producer=root)


def test_report_authors_materialize_the_same_shared_skill(tmp_path):
    shared = _PRESETS_ROOT / 'skills' / _REPORT_SKILL
    assert skills.metadata(shared)['name'] == _REPORT_SKILL
    assert digest_tree(shared)[0] == _REPORT_SKILL_DIGEST
    state = State(tmp_path / 'state')
    for preset in ('evidence-report', 'optimization-report'):
        ref, = workflows.install_preset(state, preset)['agents']
        assert not (_PRESETS_ROOT / 'agents' / ref['id'] / 'skills' / _REPORT_SKILL).exists()
        materialized = agents.get(state, ref['id'], ref['version'])
        destination = Path(materialized['path']) / 'skills' / _REPORT_SKILL
        assert materialized['digest'] == ref['digest']
        assert inventory_tree(destination) == inventory_tree(shared)
        for method in destination.parent.glob('*/SKILL.md'):
            text = method.read_text(encoding='utf-8')
            assert 'Markdown only' in text and 'explicitly requests HTML' in text


@pytest.fixture
def preset_copy(tmp_path, monkeypatch):
    source = tmp_path / 'presets'
    shutil.copytree(_PRESETS_ROOT, source)
    monkeypatch.setattr(workflows, '_PRESETS', source)
    return source


@pytest.mark.parametrize(('damage', 'error'), [
    ('missing', 'Missing bundled shared Skill'),
    ('digest-mismatch', 'Bundled shared Skill digest mismatch'),
    ('embedded-collision', 'Bundled shared Skill collides with an embedded resource'),
    ('case-collision', 'case-insensitive path collisions'),
    ('library-case-collision', 'Bundled shared Skill library has case-insensitive path collisions'),
    ('library-file', 'Bundled shared Skill library requires a real directory'),
    pytest.param('library-link', 'link', marks=pytest.mark.skipif(os.name != 'posix', reason='POSIX symlink fixture')),
    pytest.param('root-link', 'link', marks=pytest.mark.skipif(os.name != 'posix', reason='POSIX symlink fixture')),
    pytest.param('file-link', 'link', marks=pytest.mark.skipif(os.name != 'posix', reason='POSIX symlink fixture')),
])
def test_invalid_shared_skill_blocks_listing_and_install(tmp_path, preset_copy, damage, error):
    shared = preset_copy / 'skills' / _REPORT_SKILL
    local = preset_copy / 'agents' / 'ergora-evidence-report-author' / 'skills' / _REPORT_SKILL
    if damage == 'missing':
        shutil.rmtree(shared)
    elif damage == 'digest-mismatch':
        with (shared / 'SKILL.md').open('ab') as stream:
            stream.write(b'\nA changed shared resource.\n')
    elif damage == 'embedded-collision':
        shutil.copytree(shared, local)
    elif damage == 'case-collision':
        alias = local.with_name(local.name.upper())
        shutil.copytree(shared, alias)
        if local.exists():
            pytest.skip('Requires a case-sensitive filesystem')
    elif damage == 'library-case-collision':
        alias = shared.with_name(shared.name.upper())
        if alias.exists():
            pytest.skip('Requires a case-sensitive filesystem')
        shutil.copytree(shared, alias)
    elif damage == 'library-file':
        shutil.rmtree(shared.parent)
        shared.parent.write_text('Invalid shared Skill library')
    elif damage == 'library-link':
        replacement = shared.parent.rename(tmp_path / 'shared-skills')
        shared.parent.symlink_to(replacement, target_is_directory=True)
    elif damage == 'root-link':
        replacement = shared.rename(tmp_path / 'shared-skill')
        shared.symlink_to(replacement, target_is_directory=True)
    else:
        entry = shared / 'SKILL.md'
        replacement = entry.rename(tmp_path / entry.name)
        entry.symlink_to(replacement)

    state = State(tmp_path / 'state')
    with pytest.raises(ValueError, match=error):
        workflows.presets()
    with pytest.raises(ValueError, match=error):
        workflows.install_preset(state, 'evidence-report')
    assert all(not library.exists() for library in _definition_libraries(state))


@pytest.mark.skipif(os.name != 'posix', reason='POSIX executable bits fixture')
def test_shared_skill_materializes_attachments_empty_directories_and_context(tmp_path, preset_copy):
    shared = preset_copy / 'skills' / _REPORT_SKILL
    (shared / 'assets' / 'empty').mkdir(parents=True)
    attachment = shared / 'assets' / 'helper.sh'
    attachment.write_bytes(b'#!/bin/sh\nexit 0\n')
    attachment.chmod(0o755)
    guide = shared / 'guide.md'
    guide_bytes = b'A frozen context resource from the shared Skill.\n'
    guide.write_bytes(guide_bytes)
    source = preset_copy / 'agents' / 'ergora-evidence-report-author' / 'agent.json'
    definition = json.loads(source.read_bytes())
    definition['resources'][1]['digest'] = digest_tree(shared)[0]
    definition['resources'].append({
        'id': 'shared-context', 'kind': 'context', 'path': f'skills/{_REPORT_SKILL}/{guide.name}',
        'sha256': sha256(guide.read_bytes()).hexdigest(),
    })
    source.write_text(json.dumps(definition), encoding='utf-8')

    direct = tmp_path / 'complete-agent'
    shutil.copytree(source.parent, direct)
    shutil.copytree(shared, direct / 'skills' / _REPORT_SKILL)
    agent_digest = agents.inspect_bundle(direct)['digest']
    root = preset_copy / 'workflows' / 'ergora-evidence-report' / 'workflow.json'
    workflow = json.loads(root.read_bytes())
    workflow['nodes'][0]['ref']['digest'] = agent_digest
    root.write_text(json.dumps(workflow), encoding='utf-8')
    catalog_file = preset_copy / 'presets.json'
    catalog = json.loads(catalog_file.read_bytes())
    entry = catalog['presets']['evidence-report']
    entry['bundle_sha256'] = workflows.preset_bundle_sha256({
        kind + 's': [workflows.preset_reference(preset_copy, kind, name) for name in entry[kind + 's']]
        for kind in ('agent', 'workflow')
    })
    catalog_file.write_bytes(json.dumps(catalog).encode())

    state = State(tmp_path / 'state')
    installed = workflows.install_preset(state, 'evidence-report')
    ref, = installed['agents']
    assert ref['digest'] == agent_digest
    manifest = _manifest(state, installed['root'], tmp_path / 'manifest')
    shutil.rmtree(shared)
    _remove_definition_libraries(state)
    frozen_agent = manifest / 'assets' / 'agent-definitions' / 'objects' / agent_digest
    assert inventory_tree(frozen_agent) == inventory_tree(direct)
    graph = workflows.inspect_manifest(manifest, material=True)['composition']
    leaf, = (item for item in graph['instances'] if item['kind'] == 'agent')
    resource = next(item for item in leaf['resources'] if item['id'] == 'shared-context')
    assert resource['text'] == guide_bytes.decode('utf-8')


@pytest.mark.parametrize(('name', 'expected_sha256'), [
    ('ergora-pretraining-reviewer', 'a6b96040a0eee3951462bc3bf97aa6509dcc8a87b27cd75ad4bcbe406bdd0e25'),
    ('ergora-posttraining-reviewer', 'd253456d3d7c741e666ba7c0cead26a0983773adcf1bf1efade71b3914ff2508'),
])
def test_extracted_domain_review_skills_are_valid_and_preserve_the_original_method(name, expected_sha256):
    skill = _PRESETS_ROOT / 'skills' / name
    assert skills.metadata(skill)['name'] == name
    _, files = digest_tree(skill)
    assert files == {'SKILL.md': {'sha256': expected_sha256, 'executable_bits': 0}}


def test_dev_refactor_skill_is_valid_and_within_lightweight_budget():
    skill = _PRESETS_ROOT / 'skills' / 'ergora-dev-refactor'
    meta = skills.metadata(skill)
    assert meta['name'] == 'ergora-dev-refactor'
    raw = (skill / 'SKILL.md').read_bytes()
    assert len(raw) <= 2048
    text = raw.decode('utf-8')
    assert 'Refactoring parity' in text and 'Scope and subtraction' in text
    assert 'verified active caller' in text and 'Reopen retention immediately' in text


@pytest.fixture
def template_forge(tmp_path):
    state = State(tmp_path / 'state')
    recipe = workflows.install_preset(state, 'template-forge')
    manifest = _manifest(state, recipe['root'], tmp_path / 'manifest')
    return state, recipe, manifest


def test_template_forge_freezes_one_root_method_and_stage2_workspace_loop(template_forge):
    state, recipe, manifest = template_forge
    root = recipe['root']
    assert (recipe['runtime'], root['id'], root['version']) == ('workspace-loop', _FORGE_ROOT, '2.0.4')
    assert workflows.presets_by_id()['template-forge']['revise_from'] == 'root/author-and-pack'
    assert recipe['workflows'] == [root]
    shared = _PRESETS_ROOT / 'skills' / _FORGE_ROOT
    raw = (shared / 'SKILL.md').read_bytes()
    assert skills.metadata(shared)['name'] == _FORGE_ROOT
    assert len(raw) <= 4500 and raw.startswith(b'---\n') and raw.endswith(b'\n') and b'\r' not in raw
    sections = raw.decode('utf-8').split('\n## ')[1:]
    assert 3 <= len(sections) <= 4
    assert len({section.splitlines()[0] for section in sections}) == len(sections)
    assert all(section.partition('\n')[2].strip() for section in sections)
    method_text = raw.decode('utf-8')
    assert 'workspace-task-mcp' in method_text
    assert 'adversarial pair experiment' in method_text
    assert 'scoped task evidence or versioned case notes' in method_text

    bundle = workflows.get(state, root['id'], root['version'])
    skill_resource, = (item for item in bundle['resources'] if item['kind'] == 'skill')
    assert skill_resource['path'] + '/SKILL.md' == _FORGE_METHOD
    assert skill_resource['digest'] == digest_tree(shared)[0]
    assert inventory_tree(Path(bundle['path']) / skill_resource['path']) == inventory_tree(shared)
    assert workflows.import_bundle(state, Path(bundle['path']))['digest'] == root['digest']
    _remove_definition_libraries(state)

    workflow, author, audit = workflows.inspect_manifest(manifest, material=True)['composition']['instances']
    task = {'input': 'task'}
    proposal = {'node': _AUTHOR, 'output': 'result'}
    assert workflow['ref'] == root and bundle['definition']['inputs'] == ['task']
    assert workflow['outputs'] == {'proposal': proposal, 'result': {'node': _AUDITOR, 'output': 'result'}}
    assert (author['path'], author['role'], author['depends_on']) == ('root/' + _AUTHOR, 'implementer', [])
    assert author['inputs'] == {'task': task}
    assert (audit['path'], audit['role'], audit['review_requirement']) == ('root/' + _AUDITOR, 'reviewer', 'required')
    assert audit['depends_on'] == [author['path']]
    assert audit['inputs'] == {'task': {'fields': {'task': task, 'proposal': proposal}}}
    assert recipe['agents'] == [author['ref'], audit['ref']]
    assert author['ref']['digest'] != audit['ref']['digest']
    ws_perms = {'read': ['workspace', 'definitions'], 'write': ['workspace'], 'shell': True, 'network': []}
    ro_perms = {'read': ['workspace', 'definitions'], 'write': [], 'shell': False, 'network': []}
    assert workflow['permissions'] == ws_perms
    astra = {'tool': 'codex', 'model': 'gpt-6.3-astra', 'reasoning_effort': 'high'}
    assert author['invocation_minimum'] == astra
    assert author['backend_request'] == {**astra, 'sandbox': 'current-container'}
    assert audit['invocation_minimum'] == audit['backend_request'] == {
        'tool': 'antigravity-cli', 'model': 'gemini-4-neon-xhigh', 'effort': 'xhigh',
    }
    assert author['permissions'] == ws_perms
    assert audit['permissions'] == ro_perms
    assert bundle['definition']['limits']['material_bytes'] == 262144
    for leaf, agent_id, expected_ver in (
        (author, 'ergora-template-author', '2.0.3'),
        (audit, 'ergora-template-stress-auditor', '2.0.1'),
    ):
        assert (leaf['ref']['id'], leaf['ref']['version']) == (agent_id, expected_ver)
        method, = (r for r in leaf['resources'] if r['id'] == 'ergora-template-forge-skill')
        assert ('ergora-workspace-navigation' in leaf['prompt']) is (leaf is author)
        origin, = method['sources']
        assert origin['instance'] == 'root' and origin['definition'] == root
        assert leaf['material_bytes'] == len(leaf['prompt'].encode()) <= 12_000


@pytest.mark.parametrize('node', [_AUTHOR, _AUDITOR])
def test_template_forge_compiles_scoped_ports_and_delivers_the_method(template_forge, tmp_path, node):
    _, _, manifest = template_forge
    checked = workflows.inspect_manifest(manifest, material=True)
    path = 'root/' + node
    task = {'caller': 'Author and empirically stress-test a Stage-2 workflow preset.'}
    response = json.dumps({'git_head': 'a' * 40, 'summary': 'Synced and stress-tested.'})
    author_result = {'summary': 'Materialized and verified template.', 'artifacts': {'response': response}}
    port = task if node == _AUTHOR else {'task': task, 'proposal': author_result}
    payload = json.dumps(port, separators=(',', ':')).encode()
    graph = checked['composition']
    _, prompt = workflows.compile_input(graph, path, payload, 32_768, input_origin='workflow-port', leaf_scope_note=True)
    assert workflows.LEAF_SCOPE_NOTE.encode() in prompt and prompt.endswith(payload)
    with pytest.raises(workflows.PromptCapacityError, match='exceeds the input byte limit'):
        workflows.compile_input(graph, path, payload, len(prompt) - 1, input_origin='workflow-port', leaf_scope_note=True)

    # A single selected leaf can consume the same supplied prerequisites without running a sibling.
    run_id = '1' * 32
    source = tmp_path / f'{run_id}.input'
    workflows.prepare_input_from_manifest(manifest, path, payload, source, 32_768,
                                          inventory_root=tmp_path, manifest_digest=checked['digest'])
    selected = workflows.inspect_input(source, material=True)
    raw = (_PRESETS_ROOT / _FORGE_METHOD).read_bytes()
    assert selected['request']['instance'] == path and selected['prompt'].endswith(payload.decode())
    assert selected['prompt'].count(raw.decode()) == 1
    scope = tmp_path / f'{run_id}.scope.json'
    frozen = mcp.freeze(selected, run_id, scope)
    view = mcp.ResourceView.load(scope, frozen['sha256'])
    uri = f"definitions/workflow/{_FORGE_ROOT}/{graph['root']['version']}/{_FORGE_METHOD}"
    assert view.read(uri)['content'].encode() == raw
    assert all(entry['inlined_in_prompt'] for entry in view.list()['files'])


def test_template_forge_rejects_changed_shared_method_before_install(tmp_path, preset_copy):
    with (preset_copy / _FORGE_METHOD).open('ab') as stream:
        stream.write(b'\n')
    with pytest.raises(ValueError, match='Bundled shared Skill digest mismatch'):
        workflows.presets()
    state = State(tmp_path / 'state')
    with pytest.raises(ValueError, match='Bundled shared Skill digest mismatch'):
        workflows.install_preset(state, 'template-forge')
    assert all(not path.exists() for path in _definition_libraries(state))


def test_template_forge_rejects_auditor_bound_to_author_digest(tmp_path, preset_copy):
    file = preset_copy / 'workflows' / _FORGE_ROOT / 'workflow.json'
    definition = json.loads(file.read_bytes())
    author, audit = definition['nodes']
    audit['ref']['digest'] = author['ref']['digest']
    file.write_bytes(json.dumps(definition).encode())
    state = State(tmp_path / 'state')
    with pytest.raises(ValueError, match='Bundled preset differs from its pinned definition closure'):
        workflows.install_preset(state, 'template-forge')

    # Pin the altered fixture so installation reaches the auditor's own digest check.
    catalog_file = preset_copy / 'presets.json'
    catalog = json.loads(catalog_file.read_bytes())
    entry = catalog['presets']['template-forge']
    entry['bundle_sha256'] = workflows.preset_bundle_sha256({
        kind + 's': [workflows.preset_reference(preset_copy, kind, name) for name in entry[kind + 's']]
        for kind in ('agent', 'workflow')
    })
    catalog_file.write_bytes(json.dumps(catalog).encode())
    with pytest.raises(ValueError, match='Definition reference digest mismatch: ergora-template-stress-auditor'):
        workflows.install_preset(state, 'template-forge')
    assert workflows.library(state.root).lookup(_FORGE_ROOT, '2.0.4') is None


@pytest.mark.parametrize('target', ['instructions.md', _FORGE_METHOD])
def test_template_forge_observer_changes_only_selected_root_text(template_forge, tmp_path, target):
    state, recipe, manifest = template_forge
    root = recipe['root']
    original = workflows.get(state, root['id'], root['version'])
    original_raw = (Path(original['path']) / target).read_bytes()
    before = original_raw.decode().splitlines()[-1]
    after = before + ' Cite the supplied definition digest.'
    scratch = tmp_path / 'scratch'
    candidate = retrospectives.observer_candidate(
        state, manifest, scratch, {'path': target, 'before': before, 'after': after},
        {'workflow': _FORGE_ROOT, 'editable_text': [target], 'optional_nodes': {}},
    )
    checked = workflows.inspect_manifest(Path(candidate['path']), material=True)
    ref = checked['manifest']['root']
    assert ref['version'] == '2.0.5' and ref['digest'] != root['digest']
    revised = workflows.library(scratch).get(ref['id'], ref['version'])
    assert revised['files'].keys() == original['files'].keys()
    assert {f for f in revised['files'] if revised['files'][f] != original['files'][f]} == {target, 'workflow.json'}
    assert (Path(revised['path']) / target).read_bytes() == original_raw.replace(before.encode(), after.encode())
    expected = deepcopy(original['definition'])
    expected['version'] = ref['version']
    for resource in expected['resources']:
        if resource['path'] == target:
            resource['sha256'] = revised['files'][target]['sha256']
        elif resource['path'] + '/SKILL.md' == target:
            resource['digest'] = digest_tree(Path(revised['path']) / resource['path'])[0]
    assert revised['definition'] == expected
    _, author, audit = checked['composition']['instances']
    assert [author['ref'], audit['ref']] == recipe['agents']
    assert all(after in leaf['prompt'] for leaf in (author, audit))
    assert workflows.library(state.root).lookup(_FORGE_ROOT, ref['version']) is None
    assert workflows.inspect_manifest(manifest)['manifest']['root'] == root


def test_training_optimization_specialists_compiles_seven_leaf_four_stage_dag_and_low_review_base(tmp_path):
    state = State(tmp_path / 'specialists-state')
    installed = workflows.install_preset(state, _SPECIALIST_PRESET)
    manifest = _manifest(state, installed['root'], tmp_path / 'manifest')
    review_ref = next(ref for ref in installed['workflows'] if ref['id'] == 'ergora-specialist-measurement-review')
    standalone = _manifest(state, review_ref, tmp_path / 'standalone-manifest')
    _remove_definition_libraries(state)

    graph = workflows.inspect_manifest(manifest, material=True)['composition']
    extracted = _scheduler.extract_leaves(graph)
    expected_leaves = [
        ('root/probe/inventory', 'ergora-runtime-probe-analyst', '1.0.6', 'performance-analyst', []),
        ('root/specialists/kernels-compile', 'ergora-domain-kernels-compile-analyst', '1.0.7', 'kernel-tuner', ['root/probe/inventory']),
        ('root/specialists/moe-comm', 'ergora-domain-moe-comm-analyst', '1.0.7', 'performance-analyst', ['root/probe/inventory']),
        ('root/specialists/parallel-memory', 'ergora-domain-parallel-memory-analyst', '1.0.7', 'performance-analyst', ['root/probe/inventory']),
        ('root/specialists/pipeline-schedule', 'ergora-domain-pipeline-schedule-analyst', '1.0.6', 'performance-analyst', ['root/probe/inventory']),
        (
            'root/design/synthesize',
            'ergora-experiment-designer',
            '2.1.11',
            'experiment-planner',
            [
                'root/probe/inventory',
                'root/specialists/kernels-compile',
                'root/specialists/moe-comm',
                'root/specialists/parallel-memory',
                'root/specialists/pipeline-schedule',
            ],
        ),
        (
            'root/measurement/review',
            'ergora-measurement-reviewer',
            '2.0.16',
            'reviewer',
            [
                'root/probe/inventory',
                'root/specialists/kernels-compile',
                'root/specialists/moe-comm',
                'root/specialists/parallel-memory',
                'root/specialists/pipeline-schedule',
                'root/design/synthesize',
            ],
        ),
    ]
    assert [
        (item['path'], item['ref']['id'], item['ref']['version'], item['role'], item['depends_on'])
        for item in extracted
    ] == expected_leaves

    coverage = workflows.preset_coverage(_SPECIALIST_PRESET)
    assert coverage is not None and len(coverage['canonical_directions']) == 19
    directions = coverage['canonical_directions']
    assert directions == sorted(set(directions)) and 'fsdp-sharding' in directions
    assert 'fsdp-sharding' in coverage['optional_domain_groups']['parallel-memory']['direction_ids']
    assert 'megatron-fsdp' not in json.dumps(coverage)
    assert canonical_sha256(coverage) == 'd8feb917a7257de0866a068da28438333cad7c190d82c4a2376504d9e2faafcd'
    declared = {
        leaf['path']: (leaf['agent_id'], leaf['agent_version'], leaf['role'], leaf['depends_on'])
        for leaf in coverage['required_leaves']
    }
    for group in coverage['optional_domain_groups'].values():
        declared[group['leaf_path']] = (group['agent_id'], group['agent_version'], group['role'], group['depends_on'])
    assert declared == {path: (identity, version, role, parents) for path, identity, version, role, parents in expected_leaves}

    instances_by_path = {item['path']: item for item in graph['instances'] if item['kind'] == 'agent'}
    for spec in [*coverage['required_leaves'], *coverage['optional_domain_groups'].values()]:
        leaf = instances_by_path[spec.get('leaf_path') or spec['path']]
        method, = (r for r in leaf['resources'] if r['id'] == f"{spec['agent_id']}-skill")
        assert all(f'`{direction}`' in method['text'] for direction in spec['direction_ids'])
        evidence, = (r for r in leaf['resources'] if r['id'] == 'ergora-optimization-evidence-skill')
        assert 'text-only' not in evidence['text'] and 'best measured under this budget' in evidence['text']
        assert 'file_sha256' not in evidence['text'] and 'Rung 4' not in evidence['text']
    expected_gemini = {'tool': 'antigravity-cli', 'model': 'gemini-4-neon-xhigh', 'effort': 'xhigh'}
    for leaf in instances_by_path.values():
        assert not leaf['permissions']['write'] and not leaf['permissions']['shell'] and not leaf['permissions']['network']
        assert leaf['backend_request'] == expected_gemini
        floor = 'medium' if leaf['path'] == 'root/probe/inventory' else 'xhigh'
        assert leaf['invocation_minimum'] == {**expected_gemini, 'effort': floor}
        validate_agent_minimum({'tool': 'codex', 'model': 'gpt-6.2-astra', 'reasoning_effort': 'xhigh'},
                               leaf['invocation_minimum'], allow_provider_switch=True)
    assert instances_by_path['root/measurement/review']['review_requirement'] == 'required'

    review_doc, review_bytes = workflows.compile_input(graph, 'root/measurement/review', b'Minimal proposal task.', 190_000)
    assert review_doc['prompt_bytes'] <= 30_000
    review_prompt = review_bytes.decode('utf-8')
    for marker in (
        'Declared workflow review stage: `review_stage: proposal-readiness`',
        'review_stage: measured-adoption',
        'proposal ready for authorized execution handoff (not post-execution adoption)',
        'workflow autopilot handoff export',
        'workflow autopilot handoff attach-evidence',
        'process-set PSS/shared-page + cgroup',
        'UNKNOWN',
        'operator_attestation',
        'requested vs effective',
        'earliest candidate error',
        'file::Symbol',
        'model-verification',
        'cluster-resiliency',
        'checkpoint save/resume',
        'rank-drop/recovery',
        'no user-authorized freedom was left untested',
    ):
        assert marker in review_prompt, f'Missing specialist review marker: {marker}'
    assert 'R/F/K/C/P/S/D' not in review_prompt and 'M1..Mn' not in review_prompt

    standalone_graph = workflows.inspect_manifest(standalone, material=True)['composition']
    _, standalone_bytes = workflows.compile_input(standalone_graph, 'root/review', b'Minimal proposal task.', 190_000)
    standalone_prompt = standalone_bytes.decode('utf-8')
    assert 'Default stage `measured-adoption`' in standalone_prompt
    assert 'NEVER infer or downgrade to `proposal-readiness`' in standalone_prompt
    assert 'Declared workflow review stage: `review_stage: proposal-readiness`' not in standalone_prompt

    _, design_bytes = workflows.compile_input(graph, 'root/design/synthesize', b'Minimal proposal task.', 190_000)
    design_prompt = design_bytes.decode('utf-8')
    for marker in (
        'advisory_blocker_handoffs',
        'authority_effect: "none"',
        'highest-value unresolved hypothesis',
        'cheapest probe that could falsify it',
        'best measured under this budget',
        'runtime_overlay_or_wheel',
        'cache_state',
        'zero-legacy',
        'file::Symbol',
        'experiment_cards',
        'falsified_constraints',
        'falsification_condition',
        'hardware_bound',
    ):
        assert marker in design_prompt, f'Missing specialist design marker: {marker}'
    assert 'supervisor_rationale' not in design_prompt and 'Rung 4 checkpoint save/restore' not in design_prompt


def test_specialist_subset_freezes_only_selected_groups_and_dependencies(tmp_path):
    state = State(tmp_path / 'state')
    root = workflows.install_preset(state, _SPECIALIST_PRESET)['root']
    definition = workflows.get(state, root['id'], root['version'])['definition']
    grant = {'schema_version': 1, 'permissions': definition['permissions'], 'limits': definition['limits']}
    full = workflows.preview(state.root, root['id'], root['version'], grant)
    coverage = workflows.preset_coverage_for_root(root, preset_id=_SPECIALIST_PRESET)
    assert coverage is not None

    stage = State(tmp_path / 'selected')
    selected, _ = specialist_selection.stage_selected_workflow(
        state.root, stage.root, full, coverage, {'specialist_groups': ['kernels-compile', 'moe-comm']},
    )
    assert selected['root']['digest'] != root['digest']
    manifest = _manifest(stage, selected['root'], tmp_path / 'manifest')
    _remove_definition_libraries(state)
    _remove_definition_libraries(stage)
    frozen = workflows.inspect_manifest(manifest, material=True)['composition']
    leaves = _scheduler.extract_leaves(frozen)
    probe = 'root/probe/inventory'
    kernels = 'root/specialists/kernels-compile'
    moe = 'root/specialists/moe-comm'
    design = 'root/design/synthesize'
    review = 'root/measurement/review'
    assert {leaf['path']: leaf['depends_on'] for leaf in leaves} == {
        probe: [], kernels: [probe], moe: [probe], design: [probe, kernels, moe], review: [probe, kernels, moe, design],
    }
    agents_in_closure = {ref['id'] for ref in workflows.bundle_references(frozen) if ref['kind'] == 'agent'}
    assert agents_in_closure == {leaf['ref']['id'] for leaf in leaves}


def test_engineering_review_orthogonal_compiles_four_parallel_required_leaves(tmp_path):
    state = State(tmp_path / 'orthogonal-state')
    installed = workflows.install_preset(state, 'engineering-review')
    assert workflows.install_preset(state, 'engineering-review') == installed
    assert installed['runtime'] == 'review-leaves' and installed['execution_authorized'] is False
    assert installed['root']['id'] == 'ergora-orthogonal-review' and installed['root']['version'] == '1.0.16'

    root = workflows.get(state, installed['root']['id'], installed['root']['version'])['definition']
    assert root['limits']['concurrency'] == 4
    axes = ['architecture', 'correctness', 'code-quality', 'test-quality']
    assert [node['id'] for node in root['nodes']] == [*axes, 'gather']
    assert root['nodes'][-1] == {'id': 'gather', 'join': 'all', 'depends_on': axes}
    assert root['permissions'] == {'read': ['workspace', 'definitions'], 'write': [], 'shell': False, 'network': []}
    # With no ordering policy, the same graph retains the default by-ID order.
    control = shutil.copytree(_PRESETS_ROOT / 'workflows' / root['id'], tmp_path / 'control')
    by_id = {**root, 'id': 'review-control'}
    by_id.pop('ready_order')
    (control / 'workflow.json').write_text(json.dumps(by_id), encoding='utf-8')
    workflows.import_bundle(state, control)
    control_manifest = _manifest(state, by_id, tmp_path / 'by-id')
    control_graph = workflows.inspect_manifest(control_manifest, material=True)['composition']
    assert [leaf['short_path'] for leaf in _scheduler.extract_leaves(control_graph)] == sorted(axes)
    manifest = _manifest(state, installed['root'], tmp_path / 'manifest')
    _remove_definition_libraries(state)

    graph = workflows.inspect_manifest(manifest, material=True)['composition']
    assert [leaf['short_path'] for leaf in _scheduler.extract_leaves(graph)] == axes
    dag = ReviewDAG(graph, 'root')
    removed_silo_and_overfit = (
        'strictly inside its assigned axis',
        'strictly separate from',
        'inner_dim != query_dim',
        'O_NOFOLLOW',
        'git index 120000',
        'all([])',
        'Duplication & Guard Proportionality:',
    )
    expected_leaves = {
        'root/architecture': (
            'ergora-architecture-reviewer',
            '1.0.8',
            ('1 -> 2 -> N', 'Single write-ownership', 'verified active caller',
             'use read-only `grep` over the frozen repository view when granted', 'coverage gap'),
        ),
        'root/code-quality': (
            'ergora-code-quality-reviewer',
            '1.0.7',
            ('Guard proportionality and stacked fallbacks', 'P0/P1-cleared subtraction',
             'Deduplicate formatting or lint findings against a successful, in-scope tool receipt',
             'Delegate cross-repo peer/canonical-owner `grep` only when an `architecture` reviewer is covering the run'),
        ),
        'root/correctness': (
            'ergora-correctness-quality-reviewer',
            '1.0.8',
            ('Spec compliance and target reachability', 'recompute verdicts from frozen artifacts',
             'Numerical, GPU, and distributed invariants', 'terminal-state/exit receipts'),
        ),
        'root/test-quality': (
            'ergora-test-quality-reviewer',
            '1.0.7',
            ('Real-entrypoint seams and contract-parity replay', 'CRLF/LF', 'collected 0', 'tampered display projections'),
        ),
    }
    assert set(dag.members) == set(expected_leaves) == set(dag.terminal_sources())
    assert all(not predecessors for predecessors in dag.predecessors.values())
    expected_gemini = {'tool': 'antigravity-cli', 'model': 'gemini-4-neon-xhigh', 'effort': 'xhigh'}
    expected_astra_xhigh = {'tool': 'codex', 'model': 'gpt-6.3-astra', 'reasoning_effort': 'xhigh'}
    expected_backends = {
        'root/architecture': expected_gemini,
        'root/code-quality': expected_gemini,
        'root/correctness': expected_astra_xhigh,
        'root/test-quality': expected_astra_xhigh,
    }
    for path, (agent_id, expected_version, markers) in expected_leaves.items():
        leaf = dag.members[path]
        assert leaf['ref']['id'] == agent_id and leaf['ref']['version'] == expected_version
        assert leaf['role'] == 'reviewer' and leaf['review_requirement'] == 'required'
        assert leaf['backend_request'] == expected_backends[path]
        assert leaf['invocation_minimum'] == expected_backends[path]
        assert not leaf['permissions']['write'] and not leaf['permissions']['shell'] and not leaf['permissions']['network']
        prepared = workflows.prepare_input_from_manifest(
            manifest,
            path,
            b'Review the exact candidate diff, callers, and verification evidence.',
            tmp_path / path.replace('/', '-'),
            200_000,
        )
        prompt = workflows.inspect_input(Path(prepared['path']), material=True)['prompt']
        assert 'Attachment boundary:' in prompt and 'task-mcp' in prompt and 'frozen repository views' in prompt
        assert 'Reserve `decision="request-changes"` strictly for verified blocking defects' in prompt
        assert 'pure JSON object' in prompt and 'no Markdown code fences' in prompt
        assert 'as Markdown sections' not in prompt
        assert 'canonical repository-relative path without a `repo/` prefix' in prompt
        assert 'operator-evidence/.../<sha256>.txt' in prompt
        assert 'logical attachment basename or `""`' in prompt
        assert len(prompt.encode('utf-8')) <= 12_000
        assert all(f'"{key}"' in prompt for key in ('findings', 'axis', 'severity', 'file', 'line',
                                                     'summary', 'fix', 'evidence', 'limitations'))
        assert 'blocks automatic acceptance' in prompt
        assert 'follow concrete blocking evidence across files or axes' in prompt
        for marker in markers:
            assert marker in prompt, (path, marker)
        for disallowed in removed_silo_and_overfit:
            assert disallowed not in prompt, (path, disallowed)


def test_preset_root_coverage_rejects_ambiguous_and_invalid_references(monkeypatch):
    name = "training-optimization"
    original = workflows.presets_by_id()[name]
    root = original["root"]
    catalog = {name: original}
    copied = workflows.preset_coverage_for_root(root, preset_id=name, catalog=catalog)
    assert copied is not None
    copied["canonical_directions"].clear()
    assert original["coverage"]["canonical_directions"]

    for changed in ({**root, "digest": None}, {**root, "kind": "agent"}, {"id": root["id"]}):
        with pytest.raises(ValueError):
            workflows.preset_coverage_for_root(changed, catalog=catalog)
    with pytest.raises(ValueError, match="Preset ID"):
        workflows.preset_coverage_for_root(root, preset_id="", catalog=catalog)
    with pytest.raises(ValueError, match="differs from"):
        workflows.preset_coverage_for_root({**root, "digest": "0" * 64}, preset_id=name, catalog=catalog)

    alias = {**original, "id": "another-preset"}
    with pytest.raises(ValueError, match="Multiple presets"):
        workflows.preset_coverage_for_root(root, catalog={**catalog, alias["id"]: alias})
    monkeypatch.setattr(workflows, "presets", lambda: [original, original])
    with pytest.raises(ValueError, match="duplicate preset IDs"):
        workflows.presets_by_id()


def test_historical_coverage_reuses_one_body_and_resolves_exact_original_roots():
    historical = workflows._preset_catalog()[_SPECIALIST_PRESET]['historical_coverage']
    bindings = [
        {'root': {'kind': 'workflow', 'id': 'ergora-training-specialist-proposal', 'version': version, 'digest': digest},
         'coverage_sha256': coverage_sha}
        for version, (digest, coverage_sha) in _HISTORICAL_ROOTS.items()
    ]
    assert historical['bindings'] == bindings
    assert historical['bodies'].keys() == {binding['coverage_sha256'] for binding in bindings}

    catalog = workflows.presets_by_id()
    for binding in bindings:
        root = binding['root']
        body = historical['bodies'][binding['coverage_sha256']]
        assert canonical_sha256(body) == binding['coverage_sha256']
        assert workflows.preset_coverage_for_root(root, catalog=catalog) is None
        coverage = workflows.preset_coverage_for_root(
            root, preset_id=_SPECIALIST_PRESET, catalog=catalog, include_historical=True,
        )
        assert coverage is not None and coverage == body
        coverage['canonical_directions'].clear()
        assert workflows.preset_coverage_for_root(root, catalog=catalog, include_historical=True) == body
        with pytest.raises(ValueError, match='differs from the frozen workflow root'):
            workflows.preset_coverage_for_root(
                {**root, 'digest': '0' * 64}, preset_id=_SPECIALIST_PRESET, catalog=catalog, include_historical=True,
            )
        # Historical renamed preset IDs resolve strictly on readback and never on new admission.
        assert workflows.preset_coverage_for_root(
            root, preset_id='training-optimization-specialists', catalog=catalog, include_historical=True,
        ) == body
    assert 'training-optimization-specialists' not in catalog
    assert workflows.preset_coverage('training-optimization-specialists') is None
    assert workflows.preset_coverage('training-optimization-specialists', include_historical=True) == catalog[_SPECIALIST_PRESET]['coverage']
    current_root = catalog[_SPECIALIST_PRESET]['root']
    assert workflows.preset_coverage_for_root(
        current_root, preset_id='training-optimization-specialists', catalog=catalog, include_historical=True,
    ) == catalog[_SPECIALIST_PRESET]['coverage']
    with pytest.raises(ValueError, match='differs from the frozen workflow root'):
        workflows.preset_coverage_for_root(
            current_root, preset_id='training-optimization-specialists', catalog=catalog, include_historical=False,
        )


@pytest.mark.parametrize(('damage', 'error'), [
    ('mismatched-body', 'coverage differs from the historical binding'),
    ('missing-body', 'refers to a missing coverage body'),
    ('unbound-body', 'declares an unbound historical coverage body'),
    ('empty-bindings', 'must be a nonempty list of bindings'),
    ('duplicate-root', 'multiple coverage bindings'),
    ('other-current-root', 'declares a current workflow root as historical'),
    ('other-preset-duplicate-root', 'Multiple presets declare coverage for the same historical workflow root'),
])
def test_invalid_historical_bindings_fail_listing_and_partial_lookup(monkeypatch, damage, error):
    catalog = workflows.presets_by_id()
    shipped = workflows._preset_catalog()
    historical = shipped[_SPECIALIST_PRESET]['historical_coverage']
    other = 'training-flow-map'
    if damage == 'mismatched-body':
        historical['bodies'][_HISTORICAL_COVERAGE_SHA256]['min_specialists'] = 2
    elif damage == 'missing-body':
        historical['bindings'][0]['coverage_sha256'] = '0' * 64
    elif damage == 'unbound-body':
        spare = {**historical['bodies'][_HISTORICAL_COVERAGE_SHA256], 'min_specialists': 2}
        historical['bodies'][canonical_sha256(spare)] = spare
    elif damage == 'empty-bindings':
        historical['bindings'].clear()
    elif damage == 'duplicate-root':
        historical['bindings'].append(deepcopy(historical['bindings'][0]))
    elif damage == 'other-current-root':
        historical['bindings'][0]['root'] = catalog[other]['root']
    else:
        shipped[other]['historical_coverage'] = deepcopy(historical)
    monkeypatch.setattr(workflows, '_preset_catalog', lambda: shipped)

    with pytest.raises(ValueError, match=error):
        workflows.presets()
    with pytest.raises(ValueError, match=error):
        workflows.preset_coverage_for_root(
            catalog[other]['root'], preset_id=other, catalog={other: catalog[other]}, include_historical=True,
        )


@pytest.mark.parametrize('selectors', [['../ergora-architecture-reviewer'], ['ergora-architecture-reviewer'] * 2])
def test_invalid_bundle_selectors_are_rejected_before_publication(tmp_path, monkeypatch, selectors):
    shipped = workflows._preset_catalog()
    name = 'engineering-review'
    shipped[name]['agents'] = selectors
    monkeypatch.setattr(workflows, '_preset_catalog', lambda: shipped)
    state = State(tmp_path / 'state')
    with pytest.raises(ValueError, match='canonical lowercase kebab identifier|duplicate Bundled preset agent selector'):
        workflows.presets()
    with pytest.raises(ValueError, match='canonical lowercase kebab identifier|duplicate Bundled preset agent selector'):
        workflows.install_preset(state, name)
    assert all(not library.exists() for library in _definition_libraries(state))


def test_validate_preset_coverage_rejects_malformed_declarations():
    valid = workflows.preset_coverage('training-optimization')
    assert valid is not None

    def _check_invalid(mutator, match: str) -> None:
        broken = deepcopy(valid)
        mutator(broken)
        with pytest.raises(ValueError, match=match):
            workflows._validate_preset_coverage(
                'training-optimization',
                broken,
                known_presets=set(_PRESET_BUNDLE_DIGESTS),
            )

    _check_invalid(lambda c: c.__setitem__('active_specialist_leaves', True), 'non-negative integer')
    _check_invalid(lambda c: c.__setitem__('min_specialists', True), 'non-negative integer')
    _check_invalid(lambda c: c.__setitem__('kind', 'custom'), 'kind')
    _check_invalid(lambda c: c.__setitem__('active_specialist_leaves', 3), 'must equal optional_domain_groups count')
    _check_invalid(lambda c: c.__setitem__('min_specialists', 0), '1 <= min_specialists')
    _check_invalid(lambda c: c.__setitem__('min_specialists', 5), '1 <= min_specialists')
    _check_invalid(lambda c: c.__setitem__('recommended_preset', 'no-such-preset'), 'unknown preset')
    _check_invalid(lambda c: c.__setitem__('extra_key', 1), 'keys mismatch')
    _check_invalid(lambda c: c.pop('review_leaf'), 'keys mismatch')
    _check_invalid(lambda c: c['canonical_directions'].reverse(), 'sorted')
    _check_invalid(
        lambda c: c['optional_domain_groups']['moe-comm']['direction_ids'].append('unknown-dir'),
        'unknown canonical directions',
    )
    _check_invalid(
        lambda c: c['optional_domain_groups']['moe-comm']['direction_ids'].append('kernel'),
        'more than once',
    )
    _check_invalid(
        lambda c: c['optional_domain_groups']['pipeline-schedule']['direction_ids'].clear(),
        'must be non-empty',
    )
    _check_invalid(
        lambda c: c['optional_domain_groups']['moe-comm']['direction_ids'].pop(),
        'does not cover all canonical_directions',
    )
    _check_invalid(
        lambda c: c['optional_domain_groups']['moe-comm'].__setitem__('leaf_path', 'specialists/moe-comm'),
        'root-anchored leaf path',
    )
    _check_invalid(
        lambda c: c['optional_domain_groups']['moe-comm'].__setitem__('leaf_path', 'root/probe/inventory'),
        'duplicates another declared leaf',
    )
    _check_invalid(
        lambda c: c['optional_domain_groups']['moe-comm']['depends_on'].append('root/specialists/moe-comm'),
        'cannot depend on itself',
    )
    _check_invalid(
        lambda c: c['optional_domain_groups']['moe-comm']['depends_on'].append('root/missing/leaf'),
        'undeclared leaf',
    )
    _check_invalid(
        lambda c: c['required_leaves'][0]['depends_on'].append('root/specialists/moe-comm'),
        'cycle',
    )


def test_dev_loop_freezes_stage2_workspace_loop_and_single_rule_ownership(tmp_path):
    state = State(tmp_path / 'state')
    recipe = workflows.install_preset(state, 'dev-loop')
    root = recipe['root']
    assert (recipe['runtime'], root['id'], root['version']) == ('workspace-loop', 'ergora-dev-loop', '1.0.8')
    assert workflows.presets_by_id()['dev-loop']['revise_from'] == 'root/develop'
    assert recipe['workflows'] == [root]

    shared_refactor = _PRESETS_ROOT / 'skills' / 'ergora-dev-refactor'
    manifest = _manifest(state, root, tmp_path / 'manifest')
    _remove_definition_libraries(state)

    checked = workflows.inspect_manifest(manifest, material=True)
    workflow, develop, review = checked['composition']['instances']
    task = {'input': 'task'}
    dev_output = {'node': 'develop', 'output': 'result'}
    assert workflow['ref'] == root
    assert workflow['outputs'] == {'develop': dev_output, 'result': {'node': 'review', 'output': 'result'}}
    assert (develop['path'], develop['role'], develop['depends_on']) == ('root/develop', 'implementer', [])
    assert develop['inputs'] == {'task': task}
    assert (review['path'], review['role'], review['review_requirement']) == ('root/review', 'reviewer', 'required')
    assert review['depends_on'] == ['root/develop']
    assert review['inputs'] == {'task': {'fields': {'task': task, 'develop': dev_output}}}
    assert recipe['agents'] == [develop['ref'], review['ref']]
    assert develop['ref']['digest'] != review['ref']['digest']

    ws_perms = {'read': ['workspace', 'definitions'], 'write': ['workspace'], 'shell': True, 'network': []}
    ro_perms = {'read': ['workspace', 'definitions'], 'write': [], 'shell': False, 'network': []}
    assert workflow['permissions'] == ws_perms
    assert develop['permissions'] == ws_perms
    assert review['permissions'] == ro_perms

    expected_gemini = {'tool': 'antigravity-cli', 'model': 'gemini-4-neon-xhigh', 'effort': 'xhigh'}
    expected_astra_exec_min = {'tool': 'codex', 'model': 'gpt-6.3-astra', 'reasoning_effort': 'high'}
    expected_astra_exec = {**expected_astra_exec_min, 'sandbox': 'current-container'}
    for leaf, agent_id, expected_ver, expected_req, expected_min in (
        (develop, 'ergora-dev-implementer', '1.0.5', expected_astra_exec, expected_astra_exec_min),
        (review, 'ergora-dev-reviewer', '1.0.6', expected_gemini, expected_gemini),
    ):
        assert (leaf['ref']['id'], leaf['ref']['version']) == (agent_id, expected_ver)
        assert leaf['backend_request'] == expected_req
        assert leaf['invocation_minimum'] == expected_min
        assert leaf['material_bytes'] == len(leaf['prompt'].encode()) <= 12_000

    # Single rule ownership: ergora-dev-refactor attaches ONLY to develop; review keeps one verdict schema.
    dev_skills = {r['id']: r for r in develop['resources'] if r['kind'] == 'skill'}
    rev_skills = {r['id']: r for r in review['resources'] if r['kind'] == 'skill'}
    assert set(dev_skills) == {'ergora-dev-refactor-skill', 'ergora-dev-implementer-skill', 'ergora-workspace-navigation-skill'}
    assert dev_skills['ergora-dev-refactor-skill']['text'] == (shared_refactor / 'SKILL.md').read_text(encoding='utf-8')
    assert set(rev_skills) == {'ergora-dev-reviewer-skill'}
    assert 'ergora-design-rfc-review' not in review['prompt']
    assert 'accept, revise or defer' not in review['prompt']
    for marker in ('HEAD == round_end_head', 'git_status_short', 'mcp_ergora_task_grep', 'Failure-path, recovery & rollback'):
        assert marker in review['prompt'], marker
    for marker in ('After the final commit', 'git rev-parse HEAD', 'RED->GREEN', '$ERGORA_ROUND_EVIDENCE_DIR'):
        assert marker in develop['prompt'], marker

    # Scoped port compilation & frozen Task MCP resource scope work cleanly for both leaves.
    for path, port in (
        ('root/develop', {'task': 'Add currency formatting via canonical helper.'}),
        ('root/review', {'task': 'Add currency formatting.', 'develop': {'summary': 'Done', 'artifacts': {'response': 'HEAD ok'}}}),
    ):
        payload = json.dumps(port, separators=(',', ':')).encode()
        run_id = ('2' if path.endswith('develop') else '3') * 32
        source = tmp_path / f'{run_id}.input'
        workflows.prepare_input_from_manifest(
            manifest, path, payload, source, 32_768,
            inventory_root=tmp_path, manifest_digest=checked['digest'],
        )
        selected = workflows.inspect_input(source, material=True)
        assert selected['request']['instance'] == path and selected['prompt'].endswith(payload.decode())
        scope = tmp_path / f'{run_id}.scope.json'
        frozen = mcp.freeze(selected, run_id, scope)
        view = mcp.ResourceView.load(scope, frozen['sha256'])
        assert all(entry['inlined_in_prompt'] for entry in view.list()['files'])


def test_dev_loop_attaches_shared_rca_skill_for_troubleshooting_and_diagnosis_only(tmp_path):
    state = State(tmp_path / 'debug-state')
    recipe = workflows.install_preset(state, 'dev-loop')
    root = recipe['root']
    assert 'debug-loop' not in workflows.presets_by_id()

    shared_rca = _PRESETS_ROOT / 'skills' / 'ergora-root-cause-diagnosis'
    rca_raw = (shared_rca / 'SKILL.md').read_bytes()
    assert skills.metadata(shared_rca)['name'] == 'ergora-root-cause-diagnosis'
    assert len(rca_raw) <= 2048 and rca_raw.startswith(b'---\n') and rca_raw.endswith(b'\n') and b'\r' not in rca_raw

    leaf_skill_root = tmp_path / 'leaf-skills'
    workflows.stage_leaf_skills(
        leaf_skill_root,
        {'root/develop': ['ergora-root-cause-diagnosis'], 'root/review': ['ergora-root-cause-diagnosis']},
        indexed_leaves={'root/develop', 'root/review'},
    )
    definition = workflows.get(state, root['id'], root['version'])['definition']
    grant = {'schema_version': 1, 'permissions': definition['permissions'], 'limits': definition['limits']}
    manifest = tmp_path / 'manifest'
    workflows.prepare_manifest(
        state.root, root['id'], root['version'], grant, manifest, leaf_skill_root=leaf_skill_root,
    )
    _remove_definition_libraries(state)

    checked = workflows.inspect_manifest(manifest, material=True)
    _, develop, reviewer = checked['composition']['instances']
    for leaf in (develop, reviewer):
        assert leaf['material_bytes'] == len(leaf['prompt'].encode()) <= 12_000
        attached_skills = {r['id']: r for r in leaf['resources'] if r['kind'] == 'skill'}
        assert 'ergora-root-cause-diagnosis' in attached_skills

    run_id = '2' * 32
    source = tmp_path / f'{run_id}.input'
    workflows.prepare_input_from_manifest(
        manifest, 'root/review', b'{"task":"Audit fix","develop":{"summary":"fixed"}}',
        source, 32_768, inventory_root=tmp_path, manifest_digest=checked['digest'],
    )
    selected = workflows.inspect_input(source, material=True)
    scope = tmp_path / f'{run_id}.scope.json'
    frozen = mcp.freeze(selected, run_id, scope)
    view = mcp.ResourceView.load(scope, frozen['sha256'])
    rca_digest = digest_tree(shared_rca)[0]
    assert view.read(f'definitions/shared-skills/ergora-root-cause-diagnosis/{rca_digest}/SKILL.md')['content'].encode() == rca_raw


def test_loop_reviewers_reserve_request_changes_for_blocking_defects():
    for agent_id in (
        'ergora-template-stress-auditor',
        'ergora-measurement-reviewer',
        'ergora-dev-reviewer',
    ):
        text = (_PRESETS_ROOT / 'agents' / agent_id / 'instructions.md').read_text(encoding='utf-8')
        assert 'blocking defects' in text
        assert 'non-blocking notes under `approve`' in text



def test_preset_skill_audit_contracts_and_rubric_clauses():
    """Verify every audited preset Skill contract fix, sharpened rubric, and exit-code preservation clause."""
    # Missing baseline/source identity admits a legal non-JSON/null output without inventing digests.
    flow_map_skill = (
        _PRESETS_ROOT / 'agents' / 'ergora-training-flow-analyst' / 'skills' / 'ergora-training-flow-map' / 'SKILL.md'
    ).read_text(encoding='utf-8')
    assert 'When both `baseline.raw_sha256` and `source.source_sha256` are supplied' in flow_map_skill
    assert 'do not emit the JSON object or invent a digest' in flow_map_skill
    assert 'artifacts.response = null' in flow_map_skill

    # Template-forge distinguishes no-change, no-prior-incumbent, and known-incumbent missing digest.
    forge_skill = (_PRESETS_ROOT / 'skills' / 'ergora-template-forge' / 'SKILL.md').read_text(encoding='utf-8')
    forge_auditor = (_PRESETS_ROOT / 'agents' / 'ergora-template-stress-auditor' / 'instructions.md').read_text(encoding='utf-8')
    assert 'emit `no-change`' in forge_skill
    assert 'if no prior incumbent exists, record `incumbent: none`' in forge_skill
    assert 'keep its identity and record `incumbent_digest: missing`' in forge_skill
    assert '/tmp/' not in forge_skill
    assert 'inspecting every authored `workflow.json`' in forge_auditor
    assert 'require no newly authored `agent.json`' in forge_auditor
    assert '`incumbent: none` only when no prior incumbent exists' in forge_auditor
    assert '`incumbent_digest: missing`' in forge_auditor
    assert 'explicit `CLEAN` / no-finding `approve`' in forge_auditor

    # Dev-refactor proportional review avoids mandating engineering-review on every change.
    dev_refactor = (_PRESETS_ROOT / 'skills' / 'ergora-dev-refactor' / 'SKILL.md').read_text(encoding='utf-8')
    assert 'integration or merge boundary' in dev_refactor
    assert 'per integrable change' not in dev_refactor

    # Code-quality deduplicates against successful in-scope tool receipts and retains standalone peer lookup.
    code_quality = (
        _PRESETS_ROOT / 'agents' / 'ergora-code-quality-reviewer' / 'skills' / 'ergora-code-quality-reviewer' / 'SKILL.md'
    ).read_text(encoding='utf-8')
    assert 'Deduplicate formatting or lint findings against a successful, in-scope tool receipt' in code_quality
    assert 'a missing or failed tool run covers nothing' in code_quality
    assert 'Skip formatting or lint already enforced' not in code_quality
    assert 'in standalone code-quality review, retain the frozen-repository peer lookup' in code_quality

    # Missing logs, upstream PR-description prose, and candidate/handoff claims have distinct rules across review scopes.
    ortho_path = _PRESETS_ROOT / 'workflows' / 'ergora-orthogonal-review' / 'instructions.md'
    ortho = ortho_path.read_text(encoding='utf-8')
    assert len(ortho.encode('utf-8')) <= 3734
    assert 'canonical repository-relative path without a `repo/` prefix' in ortho
    assert 'operator-evidence/.../<sha256>.txt' in ortho
    assert 'logical attachment basename or `""`' in ortho
    review_guides = [ortho]
    for skill_name in ('ergora-pretraining-reviewer', 'ergora-posttraining-reviewer'):
        text = (_PRESETS_ROOT / 'skills' / skill_name / 'SKILL.md').read_text(encoding='utf-8')
        review_guides.append(text)
        assert 'missing required evidence always blocks approval' not in text
        assert 'approve with non-blocking notes' in text
        assert 'explicit `CLEAN` / no-finding `approve` when the finding set is empty' in text
    for guide in review_guides:
        assert 'review_scope' in guide and '`static-only` (default)' in guide
        assert 'upstream PR-description/requirements prose' in guide
        assert '`limitations`' in guide and 'unsubstantiated green claim' in guide
        assert 'candidate diff or an in-run handoff' in guide
        assert '`verified-ci`' in guide and 'missing or unverified' in guide and '`request-changes`' in guide
    test_quality = (
        _PRESETS_ROOT / 'agents' / 'ergora-test-quality-reviewer' / 'skills' / 'ergora-test-quality-reviewer' / 'SKILL.md'
    ).read_text(encoding='utf-8')
    assert 'in `static-only`, record unverified external PR-description or requirements test/CI prose under `limitations`' in test_quality
    assert 'In `verified-ci`, or for committed verification artifacts and in-run handoff claims' in test_quality

    # All 4 domain analyst Skills preserve statically provable source/config defects when runtime traces are absent.
    for agent_name in (
        'ergora-domain-kernels-compile-analyst',
        'ergora-domain-moe-comm-analyst',
        'ergora-domain-parallel-memory-analyst',
        'ergora-domain-pipeline-schedule-analyst',
    ):
        text = (_PRESETS_ROOT / 'agents' / agent_name / 'skills' / agent_name / 'SKILL.md').read_text(encoding='utf-8')
        assert 'still report statically provable source or config defects' in text
        assert 'source, or config, return only' in text

    # Measurement-reviewer cleanly partitions proposal-readiness vs measured-adoption and requires a terminal receipt.
    measurement = (
        _PRESETS_ROOT / 'agents' / 'ergora-measurement-reviewer' / 'skills' / 'ergora-measurement-reviewer' / 'SKILL.md'
    ).read_text(encoding='utf-8')
    assert 'In `proposal-readiness`, do not reject solely for absent post-execution measurements.' in measurement
    assert 'plan (in `proposal-readiness`) or require executed (in `measured-adoption`)' in measurement
    assert 'candidate-matched successful terminal receipt' in measurement

    # Optimization-report keeps response contract and preserves command exit status.
    opt_report = (
        _PRESETS_ROOT / 'agents' / 'ergora-optimization-report-author' / 'skills' / 'ergora-optimization-report' / 'SKILL.md'
    ).read_text(encoding='utf-8')
    assert 'Return `markdown`, `html`, `sources` and `limitations` in the existing response string.' in opt_report
    assert 'preserve exit status in any quoted diagnostic command' in opt_report.lower()
    assert workflows._preset_catalog()['evidence-report']['bundle_sha256'] == _PRESET_BUNDLE_DIGESTS['evidence-report']

    # Exit-code-preserving full-run verification commands (no SIGPIPE truncators) and terminal-state checks.
    for rel in (
        'agents/ergora-dev-implementer/skills/ergora-dev-implementer/SKILL.md',
        'agents/ergora-optimization-executor/skills/ergora-optimization-executor/SKILL.md',
        'skills/ergora-template-forge/SKILL.md',
    ):
        text = (_PRESETS_ROOT / rel).read_text(encoding='utf-8')
        assert 'SIGPIPE' in text and 'capture' in text and '/tmp/' not in text
    assert 'explicit `CLEAN` / no-finding `approve`' in ortho
    assert 'Verify terminal state, exit/cleanup receipts' in ortho
    dev_rev = (_PRESETS_ROOT / 'agents' / 'ergora-dev-reviewer' / 'skills' / 'ergora-dev-reviewer' / 'SKILL.md').read_text(encoding='utf-8')
    assert 'explicit `CLEAN` / no-finding verdict' in dev_rev
    assert 'terminal-state safety' in dev_rev


def test_training_optimization_fork_freezes_three_leaf_blind_fork_and_contract(tmp_path):
    from ergora.autopilot import _projections

    assert workflows.LEAF_PROJECTION_MODES == _projections.PROJECTION_MODES
    listed = workflows.presets_by_id()
    fork_meta = listed['training-optimization-fork']
    assert fork_meta['runtime'] == 'optimization-loop'
    assert fork_meta['revise_from'] == 'root/calibrate'
    assert fork_meta['leaf_projections'] == {
        'root/propose': 'blind_problem_brief',
        'root/calibrate': 'lead_calibration',
        'root/review': 'reviewer_factual_manifest',
    }
    # The blind projection applies only to the fork.
    assert 'leaf_projections' not in listed['training-optimization-loop']
    assert workflows._preset_catalog()['training-optimization-loop']['bundle_sha256'] == _PRESET_BUNDLE_DIGESTS['training-optimization-loop']

    state = State(tmp_path / 'fork-state')
    recipe = workflows.install_preset(state, 'training-optimization-fork')
    assert workflows.install_preset(state, 'training-optimization-fork') == recipe
    root = recipe['root']
    assert (recipe['runtime'], root['id'], root['version']) == (
        'optimization-loop', 'ergora-training-optimization-fork', '1.0.8',
    )
    assert recipe['workflows'] == [root]

    fork_skill_dir = _PRESETS_ROOT / 'workflows' / 'ergora-training-optimization-fork' / 'skills' / 'ergora-optimization-fork'
    raw_skill = (fork_skill_dir / 'SKILL.md').read_bytes()
    assert skills.metadata(fork_skill_dir)['name'] == 'ergora-optimization-fork'
    assert len(raw_skill) <= 4000 and raw_skill.startswith(b'---\n') and raw_skill.endswith(b'\n') and b'\r' not in raw_skill
    skill_text = raw_skill.decode('utf-8')
    for marker in (
        'minimum post-warmup sample count',
        'total wall-clock cap',
        'inconclusive',
        'retain the incumbent unchanged',
        'recoverable critical-path cost on the same effective workload',
        'credible compensating gains',
        'matched effective payload',
        'Never reuse unverified incumbent telemetry across rounds',
        'refs/ergora/fork/',
    ):
        assert marker in skill_text, marker

    manifest = _manifest(state, root, tmp_path / 'manifest')
    _remove_definition_libraries(state)
    checked = workflows.inspect_manifest(manifest, material=True)
    workflow, propose, calibrate, review = checked['composition']['instances']
    assert workflow['ref'] == root
    assert (propose['path'], propose['role'], propose['depends_on']) == ('root/propose', 'experiment-planner', [])
    assert (calibrate['path'], calibrate['role'], calibrate['depends_on']) == ('root/calibrate', 'implementer', ['root/propose'])
    assert (review['path'], review['role'], review['review_requirement'], review['depends_on']) == (
        'root/review', 'reviewer', 'required', ['root/calibrate'],
    )
    assert propose['ref']['id'] == 'ergora-blind-optimization-proposer'
    assert calibrate['ref']['id'] == 'ergora-optimization-executor'
    for leaf in (calibrate, review):
        _, prompt = workflows.compile_input(checked['composition'], leaf['path'], b'Assess remote results.', 190_000)
        assert b'inputs.extra.review_stage: measured-adoption' in prompt
        assert b'base-plus-patch' in prompt and b'SHA-256' in prompt
        assert b'trusted runner and quality readback' in prompt
    assert review['ref']['id'] == 'ergora-measurement-reviewer'
    expected_gemini = {'tool': 'antigravity-cli', 'model': 'gemini-4-neon-xhigh', 'effort': 'xhigh'}
    expected_astra_exec_min = {'tool': 'codex', 'model': 'gpt-6.3-astra', 'reasoning_effort': 'high'}
    expected_astra_exec = {**expected_astra_exec_min, 'sandbox': 'current-container'}
    assert propose['backend_request'] == propose['invocation_minimum'] == expected_gemini
    assert calibrate['backend_request'] == expected_astra_exec
    assert calibrate['invocation_minimum'] == expected_astra_exec_min
    for actor in (propose, calibrate, review):
        assert ('ergora-workspace-navigation' in actor['prompt']) is (actor is calibrate)
    assert review['backend_request'] == review['invocation_minimum'] == expected_gemini
    assert propose['permissions'] == {'read': ['definitions'], 'write': [], 'shell': False, 'network': []}
    assert calibrate['permissions'] == {
        'read': ['workspace', 'definitions'], 'write': ['workspace'], 'shell': True, 'network': [],
    }
    assert review['permissions'] == {
        'read': ['workspace', 'definitions'], 'write': [], 'shell': False, 'network': [],
    }
    assert all(r['kind'] != 'context' for r in propose['resources'])
    assert workflows.preset_leaf_projections_for_root(root) == fork_meta['leaf_projections']
    assert workflows.preset_leaf_projections_for_preset('training-optimization-fork') == fork_meta['leaf_projections']
    assert workflows.preset_leaf_projections_for_preset('ergora-training-optimization-fork') is None

    wf_instructions = (
        _PRESETS_ROOT / 'workflows' / 'ergora-training-optimization-fork' / 'instructions.md'
    ).read_text(encoding='utf-8')
    assert 'inconclusive' in wf_instructions.splitlines()[3]
    review_section = skill_text.split('## Independent audit (`review`)', 1)[1]
    assert 'workspace/ws-*.md' in review_section
    assert '$ERGORA_ROUND_EVIDENCE_DIR' not in review_section


def test_sync_rejects_in_place_leaf_projections_change_and_deletion_without_version_bump(tmp_path):
    tree = Path(shutil.copytree(_PRESETS_ROOT, tmp_path / 'presets'))
    manifest = tree / 'presets.json'
    catalog = json.loads(manifest.read_bytes())
    catalog['presets']['training-optimization-fork']['leaf_projections']['root/propose'] = 'lead_calibration'
    manifest.write_text(json.dumps(catalog, indent=2) + '\n', encoding='utf-8')
    before = _preset_bytes(tree)
    result = _sync_presets('--write', '--root', tree, '--baseline', _PRESETS_ROOT, expected=2)
    assert 'Changing leaf_projections for a released root requires a new workflow version' in result
    assert _preset_bytes(tree) == before

    catalog = json.loads((_PRESETS_ROOT / 'presets.json').read_bytes())
    del catalog['presets']['training-optimization-fork']
    manifest.write_text(json.dumps(catalog, indent=2) + '\n', encoding='utf-8')
    before_del = _preset_bytes(tree)
    result_del = _sync_presets('--write', '--root', tree, '--baseline', _PRESETS_ROOT, expected=2)
    assert 'required for released leaf_projections lookup' in result_del
    assert _preset_bytes(tree) == before_del


@pytest.mark.parametrize(('damage', 'error'), [
    ('mismatched-body', 'leaf_projections differs from the historical binding'),
    ('missing-body', 'refers to a missing leaf_projections body'),
    ('unbound-body', 'declares an unbound historical leaf_projections body'),
    ('empty-bindings', 'must be a nonempty list of bindings'),
    ('duplicate-root', 'multiple leaf_projections bindings'),
    ('current-root', 'declares a current workflow root as historical'),
    ('other-preset-duplicate-root', 'Multiple presets declare leaf_projections for the same historical workflow root'),
])
def test_invalid_historical_leaf_projections_fail_listing_and_lookup(monkeypatch, damage, error):
    catalog = workflows.presets_by_id()
    shipped = workflows._preset_catalog()
    body = {
        'root/calibrate': 'lead_calibration',
        'root/propose': 'blind_problem_brief',
        'root/review': 'reviewer_factual_manifest',
    }
    body_sha = canonical_sha256(body)
    hist_root = {
        'kind': 'workflow',
        'id': 'ergora-training-optimization-fork',
        'version': '0.9.0',
        'digest': '1' * 64,
    }
    historical = {
        'bindings': [{'root': deepcopy(hist_root), 'leaf_projections_sha256': body_sha}],
        'bodies': {body_sha: deepcopy(body)},
    }
    shipped['training-optimization-fork']['historical_leaf_projections'] = historical
    other = 'training-flow-map'
    if damage == 'mismatched-body':
        historical['bodies'][body_sha]['root/calibrate'] = 'default'
    elif damage == 'missing-body':
        historical['bindings'][0]['leaf_projections_sha256'] = '0' * 64
    elif damage == 'unbound-body':
        spare = {**body, 'root/calibrate': 'default'}
        historical['bodies'][canonical_sha256(spare)] = spare
    elif damage == 'empty-bindings':
        historical['bindings'].clear()
    elif damage == 'duplicate-root':
        historical['bindings'].append(deepcopy(historical['bindings'][0]))
    elif damage == 'current-root':
        historical['bindings'][0]['root'] = catalog[other]['root']
    else:
        shipped[other]['historical_leaf_projections'] = deepcopy(historical)
    monkeypatch.setattr(workflows, '_preset_catalog', lambda: shipped)

    with pytest.raises(ValueError, match=error):
        workflows.presets()
    with pytest.raises(ValueError, match=error):
        workflows.preset_leaf_projections_for_root(hist_root, catalog={other: catalog[other]}, include_historical=True)


@pytest.mark.parametrize(('mutation', 'error'), [
    ('empty', 'non-empty mapping'),
    ('unknown-leaf', 'targets unknown leaf'),
    ('bad-mode', 'must be one of'),
    ('non-reviewer-factual', "must have role 'reviewer'"),
    ('workspace-read-on-blind', 'cannot declare workspace, write, shell, or network permissions'),
    ('write-on-blind', 'cannot declare workspace, write, shell, or network permissions'),
    ('workflow-context-resource-on-blind', 'cannot inherit context resources'),
    ('agent-context-resource-on-blind', 'cannot inherit context resources'),
])
def test_preset_leaf_projections_validation_fails_closed(tmp_path, preset_copy, mutation, error):
    catalog_path = preset_copy / 'presets.json'
    catalog = json.loads(catalog_path.read_bytes())
    entry = catalog['presets']['training-optimization-fork']
    if mutation == 'empty':
        entry['leaf_projections'] = {}
    elif mutation == 'unknown-leaf':
        entry['leaf_projections']['root/nonexistent'] = 'blind_problem_brief'
    elif mutation == 'bad-mode':
        entry['leaf_projections']['root/propose'] = 'custom_untrusted'
    elif mutation == 'non-reviewer-factual':
        entry['leaf_projections']['root/calibrate'] = 'reviewer_factual_manifest'
    elif mutation in ('workspace-read-on-blind', 'write-on-blind', 'workflow-context-resource-on-blind'):
        wf_dir = preset_copy / 'workflows' / 'ergora-training-optimization-fork'
        wf_path = wf_dir / 'workflow.json'
        wf_doc = json.loads(wf_path.read_bytes())
        if mutation == 'workspace-read-on-blind':
            wf_doc['nodes'][0]['permissions']['read'] = ['workspace', 'definitions']
        elif mutation == 'write-on-blind':
            wf_doc['nodes'][0]['permissions']['write'] = ['workspace']
        else:
            ctx_file = wf_dir / 'leaked.md'
            ctx_file.write_bytes(b'secret incumbent context\n')
            wf_doc['resources'].append({
                'id': 'leaked-context',
                'kind': 'context',
                'path': 'leaked.md',
                'sha256': sha256(ctx_file.read_bytes()).hexdigest(),
            })
        wf_path.write_text(json.dumps(wf_doc, indent=2) + '\n', encoding='utf-8')
        entry['bundle_sha256'] = workflows.preset_bundle_sha256({
            kind + 's': [workflows.preset_reference(preset_copy, kind, name) for name in entry[kind + 's']]
            for kind in ('agent', 'workflow')
        })
    else:
        agent_dir = preset_copy / 'agents' / 'ergora-blind-optimization-proposer'
        agent_path = agent_dir / 'agent.json'
        agent_doc = json.loads(agent_path.read_bytes())
        ctx_file = agent_dir / 'leaked.md'
        ctx_file.write_bytes(b'secret agent context\n')
        agent_doc['resources'].append({
            'id': 'agent-context',
            'kind': 'context',
            'path': 'leaked.md',
            'sha256': sha256(ctx_file.read_bytes()).hexdigest(),
        })
        agent_path.write_text(json.dumps(agent_doc, indent=2) + '\n', encoding='utf-8')
        agent_ref = workflows.preset_reference(preset_copy, 'agent', 'ergora-blind-optimization-proposer')
        wf_path = preset_copy / 'workflows' / 'ergora-training-optimization-fork' / 'workflow.json'
        wf_doc = json.loads(wf_path.read_bytes())
        wf_doc['nodes'][0]['ref'] = agent_ref
        wf_path.write_text(json.dumps(wf_doc, indent=2) + '\n', encoding='utf-8')
        entry['bundle_sha256'] = workflows.preset_bundle_sha256({
            kind + 's': [workflows.preset_reference(preset_copy, kind, name) for name in entry[kind + 's']]
            for kind in ('agent', 'workflow')
        })
    catalog_path.write_text(json.dumps(catalog, indent=2) + '\n', encoding='utf-8')

    state = State(tmp_path / 'state')
    with pytest.raises(ValueError, match=error):
        workflows.presets()
    with pytest.raises(ValueError, match=error):
        workflows.install_preset(state, 'training-optimization-fork')
    assert all(not library.exists() for library in _definition_libraries(state))


def test_troubleshoot_loop_freezes_three_leaf_diagnose_develop_review_and_auto_repo_view(tmp_path):
    from ergora.autopilot import _store, engine
    from ergora.configuration import projects

    state = State(tmp_path / 'troubleshoot-state')
    recipe = workflows.install_preset(state, 'troubleshoot-loop')
    assert workflows.install_preset(state, 'troubleshoot-loop') == recipe
    root = recipe['root']
    assert (recipe['runtime'], root['id'], root['version']) == ('workspace-loop', 'ergora-troubleshoot-loop', '1.0.4')
    assert workflows.presets_by_id()['troubleshoot-loop']['revise_from'] == 'root/develop'
    assert recipe['workflows'] == [root]

    manifest = _manifest(state, root, tmp_path / 'manifest')
    _remove_definition_libraries(state)
    checked = workflows.inspect_manifest(manifest, material=True)
    workflow, diagnose, develop, review = checked['composition']['instances']
    assert workflow['ref'] == root
    assert (diagnose['path'], diagnose['role'], diagnose['depends_on']) == ('root/diagnose', 'inspector', [])
    assert (develop['path'], develop['role'], develop['depends_on']) == ('root/develop', 'implementer', ['root/diagnose'])
    assert (review['path'], review['role'], review['review_requirement'], review['depends_on']) == (
        'root/review', 'reviewer', 'required', ['root/diagnose', 'root/develop'],
    )
    ro_perms = {'read': ['workspace', 'definitions'], 'write': [], 'shell': False, 'network': []}
    ws_perms = {'read': ['workspace', 'definitions'], 'write': ['workspace'], 'shell': True, 'network': []}
    assert diagnose['permissions'] == ro_perms
    assert develop['permissions'] == ws_perms
    assert review['permissions'] == ro_perms

    expected_gemini = {'tool': 'antigravity-cli', 'model': 'gemini-4-neon-xhigh', 'effort': 'xhigh'}
    expected_astra_exec_min = {'tool': 'codex', 'model': 'gpt-6.3-astra', 'reasoning_effort': 'high'}
    expected_astra_exec = {**expected_astra_exec_min, 'sandbox': 'current-container'}
    for leaf, agent_id, expected_req, expected_min in (
        (diagnose, 'ergora-root-cause-diagnostician', expected_gemini, expected_gemini),
        (develop, 'ergora-dev-implementer', expected_astra_exec, expected_astra_exec_min),
        (review, 'ergora-dev-reviewer', expected_gemini, expected_gemini),
    ):
        assert leaf['ref']['id'] == agent_id
        assert leaf['backend_request'] == expected_req
        assert leaf['invocation_minimum'] == expected_min
        assert leaf['material_bytes'] == len(leaf['prompt'].encode()) <= 12_000
        diagnosis = [r for r in leaf['resources'] if r['id'] == 'ergora-root-cause-diagnosis-skill']
        assert len(diagnosis) == (1 if leaf is diagnose else 0)

    # Real admission with workspace_dir (no explicit inputs.repo_view) auto-freezes baseline repo_view for root/diagnose.
    repo = tmp_path / 'repo'
    repo.mkdir()
    subprocess.run(['git', 'init', '-q'], cwd=repo, check=True)
    subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=repo, check=True)
    subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=repo, check=True)
    (repo / 'buggy.py').write_text('def f(x):\n    return x\n', encoding='utf-8')
    subprocess.run(['git', 'add', 'buggy.py'], cwd=repo, check=True)
    subprocess.run(['git', 'commit', '-qm', 'init'], cwd=repo, check=True)
    head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()

    run_state = State(tmp_path / 'run-home')
    projects.create(run_state, 'demo', repo)
    admitted = engine.start_run(
        run_state,
        raw_config={
            'project': 'demo',
            'workflow': 'troubleshoot-loop',
            'workspace_dir': str(repo),
            'goal': 'Diagnose and fix buggy.py',
        },
        options=engine.StartOptions(auto_advance=False),
    )
    assert admitted['initial_context']['repo_view']['commit'] == head
    routes = {r['path']: r for r in admitted['admission']['routes']}
    assert routes['root/diagnose']['tool'] == 'antigravity-cli'
    assert routes['root/diagnose']['model'] == 'gemini-4-neon-xhigh'
    assert routes['root/diagnose']['mode'] == 'task-mcp'
    assert routes['root/diagnose']['requested_mode'] == 'repo-ro'
    assert routes['root/diagnose']['commit'] == head
    assert routes['root/develop']['tool'] == 'codex'
    assert routes['root/develop']['model'] == 'gpt-6.3-astra'
    assert routes['root/develop']['effective_effort'] == 'high'
    assert routes['root/develop']['mode'] == 'workspace-task-mcp'
    assert routes['root/review']['tool'] == 'antigravity-cli'
    assert routes['root/review']['model'] == 'gemini-4-neon-xhigh'
    assert routes['root/review']['mode'] == 'task-mcp'

    run_dir, loaded = _store.load_run_state(run_state, admitted['run_id'])
    leaves_by_path = {leaf['path']: leaf for leaf in loaded['leaves']}
    _, diag_view = _store.leaf_read_grants(run_dir, loaded, leaves_by_path['root/diagnose'], verify=True)
    assert isinstance(diag_view, dict) and diag_view['commit'] == head
    _, rev_view = _store.leaf_read_grants(run_dir, loaded, leaves_by_path['root/review'], verify=False)
    assert rev_view is None  # review never falls back to pre-edit baseline repo_view

    # 2-leaf dev-loop remains unaffected (no unused pre-edit repo_view frozen).
    dev_admitted = engine.start_run(
        run_state,
        raw_config={
            'project': 'demo',
            'workflow': 'dev-loop',
            'workspace_dir': str(repo),
            'goal': 'Regular feature slice',
        },
        options=engine.StartOptions(auto_advance=False),
    )
    assert 'repo_view' not in dev_admitted['initial_context']


@pytest.mark.parametrize(('damage', 'error'), [
    ('crlf', 'LF only'), ('newline', 'trailing newline'), ('frontmatter', 'description'),
    ('heading', 'Markdown heading'), ('bytes', 'exceeds 1800'), ('link', 'missing Skill file'),
    ('asset', 'missing Skill file'), ('duplicate', 'duplicate paragraph'),
])
def test_skill_hygiene_rejects_invalid_updates(preset_copy, damage, error):
    skill = preset_copy / 'skills' / 'ergora-mr-compaction' / 'SKILL.md'
    if damage == 'duplicate':
        skill = preset_copy / 'agents/ergora-dev-implementer/skills/ergora-dev-implementer/SKILL.md'
        peer = preset_copy / 'skills/ergora-dev-refactor/SKILL.md'
        for path in (skill, peer):
            path.write_bytes(path.read_bytes().split(b'\n---\n', 1)[0] + b'\n---\nCopied rule.\n')
    else:
        raw = skill.read_bytes()
        skill.write_bytes({
            'crlf': raw.replace(b'\n', b'\r\n'), 'newline': raw.rstrip(),
            'frontmatter': raw.replace(b'description:', b'other:'), 'heading': raw.replace(b'## ', b''),
            'bytes': raw + ('界' * 100).encode() + b'\n', 'link': raw + b'[missing](./guide.md)\n',
            'asset': raw + b'`assets/template.md`\n',
        }[damage])
    assert error in _sync_presets('--check-changed-skills', '--base', 'HEAD', '--root', preset_copy, expected=2)
