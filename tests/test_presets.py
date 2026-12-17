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
from fixtures.autopilot_support import REPORT_RESPONSE, report_document
from fixtures.git_support import init_git_repo
from fixtures.workflow_support import sha

import ergora.agents.mcp.audit as mcp_audit
import ergora.agents.mcp.scope as mcp_scope
import ergora.agents.mcp.view as mcp_view
from ergora.agents.workflows import flow_map
from ergora.autopilot.coordination import _scheduler
from ergora.autopilot.inputs import _views
from ergora.autopilot.policy._types import MAX_SUMMARY_CHARS
from ergora.autopilot.state import _store
from ergora.definitions import agents, evidence_report, skills, workflows
from ergora.improvement import retrospectives
from ergora.interfaces.cli import main
from ergora.review import findings, tiering
from ergora.review.dags import ReviewDAG
from ergora.storage.assets import canonical_sha256, digest_tree, inventory_tree
from ergora.storage.state import State

_PRESETS_ROOT = workflows._PRESETS
_PRESET_BUNDLE_DIGESTS = {
    'engineering-review': 'c6a3c4c4e246e235daa8ba5d6f989b8973f07dc3a68a7bbe7f5a4efe43d78e25',
    'evidence-report': '7b84de37f7be840edb0b8c694cccb4728357efac88445f79f6a9adc654a9db39',
    'template-forge': '93c021e1bcad32362ea414799400719dcb45cd05e3f5841d0fda59b35299b32f',
    'training-optimization-loop': '4f46ca50de5d0eaf96923724a722143ff1d2ebd84b8e2311dbb5cda33be0a315',
    'training-optimization-fork': '101bb3cb74e1aa7e2045143fd0e0c7ae34d40ea8eabf03c3beee970dacb7c899',
    'dev-loop': '577bd31ca666ce177eb71ccd4c26f1cfca2c620baf13267077da026429f07cb3',
    'troubleshoot-loop': '91231d2d808f1b580c5e874759e33e9a2f4e45d7fd20c44673dad4f1e989f46a',
}
_REPORT_SKILL = 'ergora-evidence-report'
_REPORT_SKILL_DIGEST = '793ca5324d2413e757b392f0c61cea62dd5e1b4a92ffe96d47416549ac254c6f'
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
    assert all(not key.startswith('historical_') for item in workflows._preset_catalog().values() for key in item)
    recipes = [workflows.install_preset(state, name) for name in listed]
    for recipe in recipes:
        name = recipe['id']
        assert recipe['execution_authorized'] is False
        assert recipe['root'] == listed[name]['root']
        refs = {kind: sorted(recipe[kind], key=lambda ref: ref['id']) for kind in ('agents', 'workflows')}
        assert canonical_sha256(refs) == _PRESET_BUNDLE_DIGESTS[name]
        assert workflows.install_preset(state, name) == recipe
    for kind, count in (('agent', 17), ('workflow', 9)):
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
    leaf = tree / 'skills' / 'ergora-optimization-evidence' / 'SKILL.md'
    leaf.write_bytes(leaf.read_bytes() + b'\nReport the original evidence source.\n')
    dirty = _preset_bytes(tree)
    report = _sync_presets('--check', *args, expected=1)
    affected = {
        Path(kind) / ref['id'] / filename
        for preset_name in ('training-optimization-loop', 'training-optimization-fork')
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
        if name not in ('training-optimization-loop', 'training-optimization-fork'):
            assert current == old[name]
    old_fork = old['training-optimization-fork']
    new_fork = workflows.install_preset(state, 'training-optimization-fork')
    expected_fork_projections = {
        'root/calibrate': 'lead_calibration',
        'root/propose': 'blind_problem_brief',
        'root/review': 'reviewer_factual_manifest',
    }
    for before, after in zip(old_fork['workflows'], new_fork['workflows'], strict=True):
        major, minor, patch = before['version'].split('.')
        assert after['version'] == f'{major}.{minor}.{int(patch) + 1}'
        assert after['digest'] != before['digest']
    for index, recipe in enumerate((old_fork, new_fork)):
        _manifest(state, recipe['root'], tmp_path / f'manifest-{index}')
    assert workflows.preset_leaf_projections_for_root(new_fork['root']) == expected_fork_projections


def test_sync_repairs_a_stale_catalog_and_recomputes_a_prompt_pin(tmp_path, monkeypatch):
    tree = Path(shutil.copytree(_PRESETS_ROOT, tmp_path / 'presets'))
    args = ('--root', tree, '--baseline', _PRESETS_ROOT)
    catalog_path = tree / 'presets.json'
    catalog = json.loads(catalog_path.read_bytes())
    catalog['presets']['engineering-review']['bundle_sha256'] = '0' * 64
    catalog_path.write_text(json.dumps(catalog, indent=2) + '\n', encoding='utf-8')
    directory = tree / 'agents' / 'ergora-evidence-report-author'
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
    flow = workflows.install_preset(state, 'evidence-report')
    assert catalog['evidence-report']['bundle_sha256'] == sha({kind: flow[kind] for kind in ('agents', 'workflows')})


@pytest.mark.parametrize('preset', ['template-forge', 'dev-loop'])
def test_sync_rejects_incomplete_catalog_before_writing_any_pins(tmp_path, preset):
    tree = Path(shutil.copytree(_PRESETS_ROOT, tmp_path / 'presets'))
    manifest = tree / 'presets.json'
    catalog = json.loads(manifest.read_bytes())
    catalog['presets'][preset]['agents'].pop()
    manifest.write_text(json.dumps(catalog), encoding='utf-8')
    prompt = tree / 'agents' / 'ergora-template-author' / 'instructions.md'
    prompt.write_bytes(prompt.read_bytes() + b'\nInclude source files.\n')
    before = _preset_bytes(tree)
    result = _sync_presets('--write', '--root', tree, '--baseline', _PRESETS_ROOT, expected=2)
    assert 'omits dependencies' in result
    assert _preset_bytes(tree) == before


def test_preset_listing_and_installation_are_offline_cli_operations(tmp_path, capsys):
    home = tmp_path / 'state'
    command = ['--home', str(home), 'workflow']
    assert main([*command, 'presets']) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed == workflows.presets()
    available = sorted(path.name for path in (_PRESETS_ROOT / "skills").iterdir() if (path / "SKILL.md").is_file())
    assert len(available) == 14 and "ergora-rsi-triage" in available
    triage = (_PRESETS_ROOT / "skills" / "ergora-rsi-triage" / "SKILL.md").read_text(encoding="utf-8")
    assert "target {kind,id}" in triage and "exp feedback" in triage
    assert "target_identity" not in triage
    assert {"ergora-security-review", "ergora-mr-compaction", "ergora-optimization-report", "ergora-training-flow-map"} <= set(available)
    assert all(item["available_shared_skills"] == available for item in listed)
    assert not home.exists()
    assert main([*command, 'install-preset', 'evidence-report']) == 0
    assert json.loads(capsys.readouterr().out)['runtime'] == 'proposal-leaves'
    assert workflows.definitions(State(home))


def test_preset_with_embedded_skills_does_not_allocate_shared_staging(tmp_path, monkeypatch):
    def unexpected_staging(**_kwargs):
        pytest.fail('The preset uses only embedded Skills')

    monkeypatch.setattr(workflows, 'tempfile', SimpleNamespace(TemporaryDirectory=unexpected_staging))
    state = State(tmp_path / 'state')
    installed = workflows.install_preset(state, 'engineering-review')
    assert installed['root']['id'] == 'ergora-orthogonal-review'


@pytest.mark.parametrize('preset, leaf_path, role', [
    ('evidence-report', 'root/author', 'inspector'),
])
def test_readonly_analysis_presets_freeze_complete_material(tmp_path, preset, leaf_path, role):
    state = State(tmp_path / 'state')
    installed = workflows.install_preset(state, preset)
    shared = _PRESETS_ROOT / 'skills' / _REPORT_SKILL
    assert skills.metadata(shared)['name'] == _REPORT_SKILL
    assert digest_tree(shared)[0] == _REPORT_SKILL_DIGEST
    ref, = installed['agents']
    assert not (_PRESETS_ROOT / 'agents' / ref['id'] / 'skills' / _REPORT_SKILL).exists()
    materialized = agents.get(state, ref['id'], ref['version'])
    destination = Path(materialized['path']) / 'skills' / _REPORT_SKILL
    assert materialized['digest'] == ref['digest']
    assert inventory_tree(destination) == inventory_tree(shared)
    for method in destination.parent.glob('*/SKILL.md'):
        text = method.read_text(encoding='utf-8')
        assert 'Markdown only' in text and 'explicitly requests HTML' in text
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


@pytest.mark.parametrize('preset, leaf, skill', [
    ('training-optimization-loop', 'root/plan', 'ergora-training-flow-map'),
    ('evidence-report', 'root/author', 'ergora-optimization-report'),
    ('dev-loop', 'root/develop', 'ergora-mr-compaction'),
    ('dev-loop', 'root/review', 'ergora-mr-compaction'),
])
def test_opt_in_skill_is_frozen_only_on_selected_leaf(tmp_path, preset, leaf, skill):
    state = State(tmp_path / 'state')
    root = workflows.install_preset(state, preset)['root']
    definition = workflows.get(state, root['id'], root['version'])['definition']
    grant = {'schema_version': 1, 'permissions': definition['permissions'], 'limits': definition['limits']}
    stage, manifest = tmp_path / 'skills', tmp_path / 'manifest'
    workflows.stage_leaf_skills(stage, {leaf: [skill]}, indexed_leaves={leaf})
    workflows.prepare_manifest(state.root, root['id'], root['version'], grant, manifest, leaf_skill_root=stage)
    shutil.rmtree(stage)
    graph = workflows.inspect_manifest(manifest, material=True)['composition']
    body = (_PRESETS_ROOT / 'skills' / skill / 'SKILL.md').read_text()
    assert [node['path'] for node in graph['instances'] if body in node.get('prompt', '')] == [leaf]
    if skill == 'ergora-optimization-report':
        template = 'optimization-report-template.md'
        frozen, = manifest.rglob(template)
        assert frozen.read_bytes() == (_PRESETS_ROOT / 'skills' / skill / 'assets' / template).read_bytes()
    if skill != 'ergora-training-flow-map':
        return
    original = {"baseline": {"raw_sha256": "a" * 64}, "source": {"source_sha256": "b" * 64}}
    task = json.dumps(original).encode()
    prepared = workflows.prepare_input_from_manifest(manifest, leaf, task, tmp_path / "input", 100_000)
    prompt = (Path(prepared["path"]) / "prompt.txt").read_text()
    example = next(line for line in prompt.splitlines() if line.startswith('{"schema_version":1,"kind":"training-flow-map"'))
    response = (example.replace("<baseline.raw_sha256>", original["baseline"]["raw_sha256"])
                .replace("<source.source_sha256>", original["source"]["source_sha256"]))
    digest = sha256(task).hexdigest()
    parsed = flow_map.validate_flow_map_payload(original, {"artifacts": {"response": response}},
                                                expected_task_sha256=digest, producer_task_sha256=digest, producer=root)
    assert parsed["map"] == "<Markdown map>"
    assert "standalone Markdown" in prompt and "frozen commit ID" in prompt and "omit missing-digest warnings" in prompt
    for incomplete in ({"repo_view": {"commit": "c" * 40}}, {**original, "baseline": {}}, {**original, "source": {}}):
        with pytest.raises(flow_map.FlowMapBlocked):
            flow_map.validate_flow_map_payload(incomplete, {"artifacts": {"response": response}},
                                                expected_task_sha256=digest, producer_task_sha256=digest, producer=root)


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
    ('ergora-pretraining-reviewer', '651fdca9364e01c4e4b53cc91165083bd01fc80e54b247691d12bbb1da205c7a'),
    ('ergora-posttraining-reviewer', 'ed35b6ed94e61a6494845c57c37949847dd89e648236880edde5c43f815b7863'),
])
def test_domain_review_skill_tree_matches_published_bytes(name, expected_sha256):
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
    assert 'verified active caller' in text and 'explicit human approval' in text


@pytest.fixture
def template_forge(tmp_path):
    state = State(tmp_path / 'state')
    recipe = workflows.install_preset(state, 'template-forge')
    manifest = _manifest(state, recipe['root'], tmp_path / 'manifest')
    return state, recipe, manifest


def test_template_forge_freezes_one_root_method_and_stage2_workspace_loop(template_forge):
    state, recipe, manifest = template_forge
    root = recipe['root']
    assert (recipe['runtime'], root['id'], root['version']) == ('workspace-loop', _FORGE_ROOT, '2.0.8')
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
    assert 'primary documentation or source' in method_text
    assert 'optional_references' in method_text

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
    assert audit['required_host_check'] == 'template-forge.counterfactual'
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
        (author, 'ergora-template-author', '2.0.5'),
        (audit, 'ergora-template-stress-auditor', '2.0.3'),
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
    port_request, prompt = workflows.compile_input(graph, path, payload, 32_768, input_origin='workflow-port')
    assert port_request["shared_task_bytes"] == len(payload)
    assert workflows.LEAF_SCOPE_NOTE.encode() + b"Workflow task port (JSON value):\n" + payload in prompt
    assert all(resource["text"].encode() in prompt for instance in graph["instances"]
               if instance["path"] == path for resource in instance["resources"])
    with pytest.raises(workflows.PromptCapacityError, match='exceeds the input byte limit'):
        workflows.compile_input(graph, path, payload, len(prompt) - 1, input_origin='workflow-port')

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
    frozen = mcp_scope.freeze(selected, run_id, scope)
    view = mcp_view.ResourceView.load(scope, frozen['sha256'])
    uri = f"definitions/workflow/{_FORGE_ROOT}/{graph['root']['version']}/{_FORGE_METHOD}"
    assert view.read(uri)['content'].encode() == raw
    shared = _PRESETS_ROOT / 'skills' / _FORGE_ROOT
    cards = skills.metadata(shared)['optional_references']
    entries = view.list()['files']
    assert {entry['uri'] for entry in entries if not entry['inlined_in_prompt']} == {
        uri.removesuffix('SKILL.md') + card for card in cards
    }
    for card in cards:
        content = view.read(uri.removesuffix('SKILL.md') + card)['content']
        assert content.encode() == (shared / card).read_bytes()
        assert content.splitlines()[0] not in selected['prompt']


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
    assert workflows.library(state.root).lookup(_FORGE_ROOT, '2.0.8') is None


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
    major, minor, patch = map(int, root['version'].split('.'))
    assert ref['version'] == f'{major}.{minor}.{patch + 1}' and ref['digest'] != root['digest']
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


@pytest.mark.parametrize(('preset', 'workflow', 'count', 'contract'), [
    ('engineering-review', tiering.FULL_WORKFLOW_ID, 4, 'engineering-review-v1'),
    ('engineering-review', tiering.COMPACT_WORKFLOW_ID, 2, 'engineering-review-v1'),
    ('engineering-review', tiering.TRIAGED_WORKFLOW_ID, 5, 'engineering-review-v1'),
    ('evidence-report', 'ergora-evidence-report', 1, 'evidence-report-v1'),
])
def test_preset_leaf_response_contracts(tmp_path, preset, workflow, count, contract):
    state = State(tmp_path / 'home')
    recipe = workflows.install_preset(state, preset)
    root = next(ref for ref in recipe['workflows'] if ref['id'] == workflow)
    frozen = _manifest(state, root, tmp_path / 'manifest')
    graph = workflows.inspect_manifest(frozen, material=True)['composition']
    leaves = _scheduler.extract_leaves(graph)
    assert len(leaves) == count
    for leaf in leaves:
        assert leaf['response_contract'] == contract
        assert findings.engineering_leaf({'leaves': leaves}, leaf['path']) is (preset == 'engineering-review')
        if preset == 'engineering-review':
            assert (leaf['role'], leaf['review_requirement']) == ('reviewer', 'required')


def test_catalog_includes_roles_unique_to_a_non_root_workflow():
    catalog = json.loads((_PRESETS_ROOT / 'presets.json').read_bytes())['presets']
    combined = catalog['engineering-review']
    for kind in ('agents', 'workflows'):
        combined[kind].extend(catalog['evidence-report'][kind])
    combined['bundle_sha256'] = workflows.preset_bundle_sha256({
        kind + 's': [workflows.preset_reference(_PRESETS_ROOT, kind, name) for name in combined[kind + 's']]
        for kind in ('agent', 'workflow')
    })
    item, = workflows.inspect_preset_catalog(_PRESETS_ROOT, {'combined': combined})
    assert item['roles'] == ['inspector', 'reviewer']


def test_engineering_review_orthogonal_compiles_four_parallel_required_leaves(tmp_path):
    state = State(tmp_path / 'orthogonal-state')
    installed = workflows.install_preset(state, 'engineering-review')
    assert workflows.install_preset(state, 'engineering-review') == installed
    assert installed['runtime'] == 'review-leaves' and installed['execution_authorized'] is False
    assert installed['root']['id'] == 'ergora-orthogonal-review' and installed['root']['version'] == '1.0.21'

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
            '1.0.12',
            ('1 -> 2 -> N', 'Single write-ownership', 'verified active caller',
             'use read-only `grep` over the frozen repository view when granted', 'coverage gap'),
        ),
        'root/code-quality': (
            'ergora-code-quality-reviewer',
            '1.0.9',
            ('Guard proportionality and stacked fallbacks', 'Safe subtraction (post-P0/P1)',
             'Check local peers and, in standalone review'),
        ),
        'root/correctness': (
            'ergora-correctness-quality-reviewer',
            '1.0.12',
            ('Spec compliance and target-caller reachability', 'Fail-closed security and zero-bypass gates',
             'Domain numerical, GPU, and distributed invariants', 'terminal states cannot silently regress'),
        ),
        'root/test-quality': (
            'ergora-test-quality-reviewer',
            '1.0.9',
            ('Real-entrypoint seams and contract-parity replay', 'CRLF/LF', 'tampered display projections',
             'contract.review_scope'),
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
        assert 'Task MCP' in prompt and 'frozen repository views' in prompt
        assert 'Deduplicate lint/type findings only with a passing in-scope receipt' in prompt
        assert 'Use `request-changes` only for verified P0/P1' in prompt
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


def test_dev_loop_freezes_stage2_workspace_loop_and_single_rule_ownership(tmp_path):
    state = State(tmp_path / 'state')
    recipe = workflows.install_preset(state, 'dev-loop')
    root = recipe['root']
    assert (recipe['runtime'], root['id'], root['version']) == ('workspace-loop', 'ergora-dev-loop', '1.0.13')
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
        (develop, 'ergora-dev-implementer', '1.0.9', expected_astra_exec, expected_astra_exec_min),
        (review, 'ergora-dev-reviewer', '1.0.9', expected_gemini, expected_gemini),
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
    for marker in ('HEAD == round_end_head', 'git_status_short', 'Task MCP `grep`', 'Failure-path, ownership, and test value'):
        assert marker in review['prompt'], marker
    for marker in ('After the final commit', 'RED->GREEN', '$ERGORA_ROUND_EVIDENCE_DIR'):
        assert marker in develop['prompt'], marker
    assert 'mcp_ergora_task_' not in review['prompt'] and 'mcp_ergora_task_' not in develop['prompt']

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
        frozen = mcp_scope.freeze(selected, run_id, scope)
        view = mcp_view.ResourceView.load(scope, frozen['sha256'])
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
    frozen = mcp_scope.freeze(selected, run_id, scope)
    view = mcp_view.ResourceView.load(scope, frozen['sha256'])
    rca_digest = digest_tree(shared_rca)[0]
    assert view.read(f'definitions/shared-skills/ergora-root-cause-diagnosis/{rca_digest}/SKILL.md')['content'].encode() == rca_raw


def test_loop_reviewers_reserve_request_changes_for_blocking_defects(tmp_path):
    state = State(tmp_path / 'reviewer-state')
    for preset, leaf_path, clauses in (
        ('template-forge', 'root/adversarial-stress-auditor', ('minor polish non-blocking', 'request-changes')),
        ('training-optimization-loop', 'root/review', ('Reserve `request-changes` for concrete, evidence-backed blocking defects', 'non-blocking under `approve`')),
        ('dev-loop', 'root/review', ('Return `request-changes` only for verified blockers', 'keeping style and polish non-blocking')),
    ):
        root = workflows.install_preset(state, preset)['root']
        manifest = _manifest(state, root, tmp_path / preset)
        graph = workflows.inspect_manifest(manifest, material=True)['composition']
        leaf = next(inst for inst in graph['instances'] if inst['path'] == leaf_path)
        for clause in clauses:
            assert clause in leaf['prompt'], (preset, clause)


@pytest.mark.parametrize('axis', ['architecture', 'correctness-quality', 'code-quality', 'test-quality'])
def test_generic_reviewer_skills_avoid_specific_topology(axis):
    name = f'ergora-{axis}-reviewer'
    text = (_PRESETS_ROOT / 'agents' / name / 'skills' / name / 'SKILL.md').read_text(encoding='utf-8')
    for literal in ('len(leaves)', 'root/develop', 'root/review', 'ergora-dev-loop', 'ergora-orthogonal-review', 'preset IDs'):
        assert literal.casefold() not in text.casefold(), (name, literal)


def test_preset_skill_audit_contracts_and_rubric_clauses():
    """Verify audited preset Skill contracts at their single semantic owners (without cross-file duplication)."""
    # Missing baseline/source identity admits a legal non-JSON/null output without inventing digests.
    flow_map_skill = (
        _PRESETS_ROOT / 'skills' / 'ergora-training-flow-map' / 'SKILL.md'
    ).read_text(encoding='utf-8')
    assert 'when both `baseline.raw_sha256` and `source.source_sha256` are supplied' in flow_map_skill
    assert 'do not emit this JSON or invent digests' in flow_map_skill
    assert 'artifacts.response = null' in flow_map_skill

    # Template-forge distinguishes no-change, no-prior-incumbent, and known-incumbent missing digest.
    forge_skill = (_PRESETS_ROOT / 'skills' / 'ergora-template-forge' / 'SKILL.md').read_text(encoding='utf-8')
    forge_auditor = (_PRESETS_ROOT / 'agents' / 'ergora-template-stress-auditor' / 'instructions.md').read_text(encoding='utf-8')
    assert 'emit `no-change`' in forge_skill
    assert 'record `incumbent: none` when no prior incumbent exists' in forge_skill
    assert 'keep the incumbent ID with `incumbent_digest: missing`' in forge_skill
    assert '/tmp/' not in forge_skill
    assert 'resolved `workflow.json`/agent/skill references' in forge_auditor
    assert '`no-change` / `incumbent: none` / `incumbent_digest: missing`' in forge_auditor
    assert 'explicit `CLEAN`' in forge_auditor

    # Dev-refactor enforces active-caller verification and subtraction without mandating review on every slice.
    dev_refactor = (_PRESETS_ROOT / 'skills' / 'ergora-dev-refactor' / 'SKILL.md').read_text(encoding='utf-8')
    assert 'Single semantic owner' in dev_refactor
    assert 'per integrable change' not in dev_refactor

    # Code-quality checks local peers and retains repository-wide lookup in standalone review.
    code_quality = (
        _PRESETS_ROOT / 'agents' / 'ergora-code-quality-reviewer' / 'skills' / 'ergora-code-quality-reviewer' / 'SKILL.md'
    ).read_text(encoding='utf-8')
    assert 'Skip formatting or lint already enforced' not in code_quality
    assert 'in standalone review, inspect the frozen repository for peers' in code_quality

    # Review scope rules live once in ergora-orthogonal-review/instructions.md; domain skills delegate without copy-pasting.
    ortho_path = _PRESETS_ROOT / 'workflows' / 'ergora-orthogonal-review' / 'instructions.md'
    ortho = ortho_path.read_text(encoding='utf-8')
    assert len(ortho.encode('utf-8')) <= 3734
    assert 'canonical repository-relative path without a `repo/` prefix' in ortho
    assert 'operator-evidence/.../<sha256>.txt' in ortho
    assert 'logical attachment basename or `""`' in ortho
    assert 'contract.review_scope' in ortho and '`static-only` (default)' in ortho
    assert 'upstream PR-description/requirements prose' in ortho
    assert '`limitations`' in ortho and 'unsubstantiated green claim' in ortho
    assert 'candidate diff or an in-run handoff' in ortho
    assert '`verified-ci`' in ortho and 'missing or unverified' in ortho and '`request-changes`' in ortho
    assert 'explicit `CLEAN` / no-finding `approve`' in ortho
    assert 'Verify terminal state, exit/cleanup receipts' in ortho
    assert 'Set `axis` to your assigned axis (even for cross-axis findings)' in ortho
    for skill_name in ('ergora-pretraining-reviewer', 'ergora-posttraining-reviewer'):
        text = (_PRESETS_ROOT / 'skills' / skill_name / 'SKILL.md').read_text(encoding='utf-8')
        assert 'missing required evidence always blocks approval' not in text
        assert 'contract.review_scope' in text

    # Measurement-reviewer separates proposal-readiness, measured-trial, and formal measured adoption + O(1) cgroup memory.
    measurement = (
        _PRESETS_ROOT / 'agents' / 'ergora-measurement-reviewer' / 'skills' / 'ergora-measurement-reviewer' / 'SKILL.md'
    ).read_text(encoding='utf-8')
    assert 'Proposal readiness' in measurement and 'do not reject solely for absent measurements' in measurement
    assert 'Formal measured adoption' in measurement and 'candidate-matched terminal receipt' in measurement
    assert 'lock-free O(1) cgroup accounting during timed steps' in measurement
    assert 'granted Job benchmarks without workspace artifacts' in measurement

    # Root-cause diagnosis keeps read-only diagnose shell-free, preserves cause vs. remedy, and adds bounded sibling sweep.
    rca_skill = (_PRESETS_ROOT / 'skills' / 'ergora-root-cause-diagnosis' / 'SKILL.md').read_text(encoding='utf-8')
    assert 'Read-only diagnostician (`shell: false`)' in rca_skill
    assert 'never attempt workspace edits or shell commands' in rca_skill
    assert 'bounded read-only `grep` checks for the exact defect signature' in rca_skill

    # Optimization-report requires reading its bundled template when granted and preserves exit status.
    opt_report = (
        _PRESETS_ROOT / 'skills' / 'ergora-optimization-report' / 'SKILL.md'
    ).read_text(encoding='utf-8')
    assert 'assets/optimization-report-template.md' in opt_report
    assert 'preserve exit status in quoted diagnostic commands' in opt_report.lower()
    assert workflows._preset_catalog()['evidence-report']['bundle_sha256'] == _PRESET_BUNDLE_DIGESTS['evidence-report']

    # Exit-code-preserving full-run verification commands (no SIGPIPE truncators) and pre-fix RED vs. post-fix GREEN clarity.
    for rel in (
        'agents/ergora-dev-implementer/skills/ergora-dev-implementer/SKILL.md',
        'agents/ergora-optimization-executor/skills/ergora-optimization-executor/SKILL.md',
        'skills/ergora-template-forge/SKILL.md',
    ):
        text = (_PRESETS_ROOT / rel).read_text(encoding='utf-8')
        assert 'SIGPIPE' in text and 'capture' in text.lower() and '/tmp/' not in text
    dev_rev = (_PRESETS_ROOT / 'agents' / 'ergora-dev-reviewer' / 'skills' / 'ergora-dev-reviewer' / 'SKILL.md').read_text(encoding='utf-8')
    assert 'explicit `CLEAN` / no-finding verdict' in dev_rev
    assert 'Distinguish expected pre-fix RED failures' in dev_rev


def test_training_optimization_fork_freezes_three_leaf_blind_fork_and_contract(tmp_path):
    from ergora.autopilot.state import _projections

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
        'optimization-loop', 'ergora-training-optimization-fork', '1.0.13',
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
        'keep the incumbent unchanged at `HEAD`',
        'recoverable critical-path cost on the same effective workload',
        'credible compensating gains',
        'matched effective workload',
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
    for actor in (propose, calibrate, review):
        assert actor['material_bytes'] == len(actor['prompt'].encode()) <= 12_000
    assert propose['ref']['id'] == 'ergora-blind-optimization-proposer'
    assert calibrate['ref']['id'] == 'ergora-optimization-executor'
    _, cal_prompt = workflows.compile_input(checked['composition'], calibrate['path'], b'Calibrate proposal.', 190_000)
    assert len(cal_prompt) <= 12_000
    assert b'refs/ergora/fork/' in cal_prompt and b'base-plus-patch' in cal_prompt
    assert b'trusted runner readback' in cal_prompt and b'SHA-256' in cal_prompt
    _, rev_prompt = workflows.compile_input(checked['composition'], review['path'], b'Assess remote results.', 190_000)
    assert len(rev_prompt) <= 12_000
    assert b'NOT the `training-optimization-loop` JSON trial contract' in rev_prompt
    assert b'base-plus-patch' in rev_prompt and b'SHA-256' in rev_prompt
    assert b'trusted training/quality readback' in rev_prompt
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
    assert 'inconclusive' in wf_instructions
    review_section = skill_text.split('## Independent audit (`review`)', 1)[1]
    assert 'workspace/ws-*.md' in review_section
    assert '$ERGORA_ROUND_EVIDENCE_DIR' not in review_section


@pytest.mark.parametrize('change', ['weaken', 'remove'])
def test_sync_rejects_in_place_leaf_projections_change_and_deletion_without_version_bump(tmp_path, change):
    tree = Path(shutil.copytree(_PRESETS_ROOT, tmp_path / 'presets'))
    manifest = tree / 'presets.json'
    catalog = json.loads(manifest.read_bytes())
    fork = catalog['presets']['training-optimization-fork']
    if change == 'remove':
        del fork['leaf_projections']
    else:
        fork['leaf_projections']['root/propose'] = 'lead_calibration'
    manifest.write_text(json.dumps(catalog, indent=2) + '\n', encoding='utf-8')
    before = _preset_bytes(tree)
    result = _sync_presets('--write', '--root', tree, '--baseline', _PRESETS_ROOT, expected=2)
    assert 'Changing leaf_projections for a released root requires a new workflow version' in result
    assert _preset_bytes(tree) == before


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
    from ergora.autopilot.coordination import engine
    from ergora.configuration import projects

    state = State(tmp_path / 'troubleshoot-state')
    recipe = workflows.install_preset(state, 'troubleshoot-loop')
    assert workflows.install_preset(state, 'troubleshoot-loop') == recipe
    root = recipe['root']
    assert (recipe['runtime'], root['id'], root['version']) == ('workspace-loop', 'ergora-troubleshoot-loop', '1.0.11')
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
    head = init_git_repo(repo, {"buggy.py": "def f(x):\n    return x\n"}, message="init")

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
    _, diag_view = _views.leaf_read_grants(run_dir, loaded, leaves_by_path['root/diagnose'], verify=True)
    assert isinstance(diag_view, dict) and diag_view['commit'] == head
    _, rev_view = _views.leaf_read_grants(run_dir, loaded, leaves_by_path['root/review'], verify=False)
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
    ('asset', 'missing Skill file'), ('nested', 'missing Skill file'), ('command', 'missing Skill file'),
    ('duplicate', 'duplicate paragraph'),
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
            'asset': raw + b'`assets/template.md`\n', 'nested': raw + b'`docs/guide.md`\n',
            'command': raw + b'`scripts/missing.py --verify`\n',
        }[damage])
    assert error in _sync_presets('--check', '--base', 'HEAD', '--root', preset_copy, expected=2)


@pytest.mark.parametrize('preset', ['training-optimization-loop', 'training-optimization-fork'])
def test_measurement_review_prompt_budget(tmp_path, preset):
    state = State(tmp_path / 'state')
    root = workflows.install_preset(state, preset)['root']
    frozen = _manifest(state, root, tmp_path / 'manifest')
    graph = workflows.inspect_manifest(frozen, material=True)['composition']
    _, prompt = workflows.compile_input(graph, 'root/review', b'Assess candidate evidence.', 16_000)
    assert len(prompt) <= 16_000


@pytest.mark.parametrize(('name', 'limit'), [
    ('ergora-measurement-reviewer', 3500), ('ergora-optimization-executor', 3800),
    ('ergora-pretraining-reviewer', 3000), ('ergora-posttraining-reviewer', 3000),
    ('ergora-optimization-report', 3000), ('ergora-training-flow-map', 3000),
    ('ergora-template-forge', 4500), ('ergora-dev-reviewer', 4500),
    ('ergora-dev-implementer', 3200), ('ergora-experiment-designer', 4000),
    ('ergora-architecture-reviewer', 3500), ('ergora-test-quality-reviewer', 3000),
    ('ergora-security-review', 2500), ('ergora-design-rfc-review', 2500),
])
def test_skill_ceiling_refuses_one_extra_byte(preset_copy, name, limit):
    skill, = preset_copy.glob(f'**/skills/{name}/SKILL.md')
    raw = skill.read_bytes()
    assert len(raw) <= limit
    skill.write_bytes(raw.ljust(limit, b'x') + b'\n')
    assert f'exceeds {limit}' in _sync_presets('--check', '--root', preset_copy, expected=2)


def test_experiment_designer_optional_references_are_on_demand_and_validated(tmp_path, preset_copy):
    state = State(tmp_path / 'opt-ref-state')
    recipe = workflows.install_preset(state, 'training-optimization-loop')
    manifest = _manifest(state, recipe['root'], tmp_path / 'manifest')
    _remove_definition_libraries(state)
    checked = workflows.inspect_manifest(manifest, material=True)
    plan_leaf = next(inst for inst in checked['composition']['instances'] if inst['path'] == 'root/plan')
    assert plan_leaf['material_bytes'] == len(plan_leaf['prompt'].encode()) <= 12_000
    skill_dir = _PRESETS_ROOT / 'agents' / 'ergora-experiment-designer' / 'skills' / 'ergora-experiment-designer'
    opt_refs = skills.metadata(skill_dir)['optional_references']
    assert len(opt_refs) == 11
    for rel in opt_refs:
        card_heading = (skill_dir / rel).read_text(encoding='utf-8').splitlines()[0]
        assert card_heading not in plan_leaf['prompt']

    run_id = '9' * 32
    prepared = tmp_path / f'{run_id}.input'
    workflows.prepare_input_from_manifest(
        manifest, 'root/plan', b'{"goal":"Optimize step time"}', prepared, 32_768,
        inventory_root=tmp_path, manifest_digest=checked['digest'],
    )
    scope_path = tmp_path / f'{run_id}.scope.json'
    frozen = mcp_scope.freeze(
        workflows.inspect_input(prepared, material=True), run_id, scope_path, max_response_bytes=9_216,
    )
    scope_doc = json.loads(scope_path.read_text(encoding='utf-8'))
    view = mcp_view.ResourceView.load(scope_path, frozen['sha256'])
    # Follow pagination across Antigravity's 9,216-byte response ceiling and verify exact 11 declared optional URIs.
    listed, offset = [], 0
    while offset is not None:
        page = view.list(offset=offset)
        listed.extend(page['files'])
        offset = page['next_offset']
    opt_entries = [item for item in listed if item.get('optional_reference') is True]
    expected_prefix = f"definitions/agent/ergora-experiment-designer/{plan_leaf['ref']['version']}/skills/ergora-experiment-designer/"
    assert {item['uri'] for item in opt_entries} == {expected_prefix + rel for rel in opt_refs}
    assert all(item['inlined_in_prompt'] is False for item in opt_entries)
    # Zero optional references read still satisfies verify_reads() cleanly.
    verified = mcp_audit.verify_reads(scope_doc, b'')
    assert verified['attachments'] == {}
    assert 'optional_references_read' not in verified

    # sync_presets rejects missing, CRLF, missing trailing LF, and exact 2500/2501-byte multibyte boundaries.
    sync_args = ('--check', '--root', preset_copy, '--baseline', _PRESETS_ROOT)
    card_copy = preset_copy / 'agents' / 'ergora-experiment-designer' / 'skills' / 'ergora-experiment-designer' / opt_refs[0]
    original = card_copy.read_bytes()
    card_copy.write_bytes(original.replace(b'\n', b'\r\n'))
    assert 'LF only' in _sync_presets(*sync_args, expected=2)
    card_copy.write_bytes(original.rstrip(b'\n'))
    assert 'trailing newline' in _sync_presets(*sync_args, expected=2)
    # Exact 2,500-byte UTF-8 multibyte card passes; 2,501 bytes fails.
    exact_2500 = b'# Card\n' + ('界' * 830).encode('utf-8') + b'a' * 2 + b'\n'
    assert len(exact_2500) == 2500
    card_copy.write_bytes(exact_2500)
    assert 'exceeds 2500' not in _sync_presets(*sync_args, expected=1)
    card_copy.write_bytes(exact_2500[:-1] + b'xx\n')
    assert 'exceeds 2500' in _sync_presets(*sync_args, expected=2)
    card_copy.unlink()
    assert 'missing declared optional reference' in _sync_presets(*sync_args, expected=2)


_OFFLINE_HEAD = """<html><head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<style>body {color: navy}</style></head><body>"""
_OFFLINE_END = "</body></html>"


@pytest.mark.parametrize("html", [
    "", _OFFLINE_HEAD + '<a href="https://example.org/paper" style="color: blue">Source</a>' + _OFFLINE_END,
])
def test_report_accepts_markdown_and_passive_offline_citations(html):
    source = {"id": "A", "reference": "paper", "identity": "not supplied", "coverage": "abstract"}
    doc = report_document(html=html, sources=[source], limitations=["Abstract only"])
    assert evidence_report.validate_evidence_report_document(doc) == json.loads(doc["artifacts"]["response"])


@pytest.mark.parametrize("response", [
    None, "", "  ", "not JSON", "[]", "{}", "```json\n" + REPORT_RESPONSE + "\n```", REPORT_RESPONSE + "\n```",
    REPORT_RESPONSE.replace('"Results"', "NaN"), REPORT_RESPONSE.replace('"Results"', "1e999"),
    '{"markdown":"first",' + REPORT_RESPONSE[1:], "[" * 1200 + "]" * 1200, "\ud800",
    REPORT_RESPONSE.replace("Results", r"\ud800"),
])
def test_report_requires_one_unfenced_bounded_json_object(response):
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="artifacts.response"):
        evidence_report.validate_evidence_report_document({"artifacts": {"response": response}})


@pytest.mark.parametrize("updates", [
    {"extra": True}, {"markdown": " "}, {"markdown": False}, {"html": None}, {"html": " "},
    {"sources": {}}, {"sources": ["unknown"]}, {"sources": [{"id": "S"}]},
    {"sources": [{"id": "S", "reference": "R", "identity": "I", "coverage": ""}]},
    {"sources": [{"id": "S", "reference": "R", "identity": "I", "coverage": "full", "extra": True}]},
    {"limitations": ""}, {"limitations": [" "]}, {"limitations": [1]},
])
def test_report_checks_each_field_and_nested_source_shape(updates):
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="Invalid evidence report"):
        evidence_report.validate_evidence_report_document(report_document(**updates))


@pytest.mark.parametrize("insert", [
    "<SCRIPT></SCRIPT>", "< script>", "<iframe>", "<form>", "<object>", "<embed>", "<base>",
    '<meta http-equiv="Refresh" content="0">', '<meta http-equiv=" Refresh " content="0">',
    "<p onClick='x'>", "<svg onload>",
    '<img src="https://example.org">', '<video poster="//example.org">', '<p background="http://example.org">',
    '<img srcset="local 1x, //example.org 2x">', '<link href="https://example.org">', '<use xlink:href="//example.org">',
    '<link rel="preload" as="image" imagesrcset="https://example.org/x.png 1x">',
    '<link rel="preload" as="image" imagesrcset="data:image/png;base64,AA== 1x, //example.org/x.png 2x">',
    '<a href="https://example.org" ping="https://example.org/p">Source</a>', '<a ping>Source</a>',
    '<a href="java&#x09;script:run()">', '<input formaction="vbscript:run()">', '<p srcdoc="data:text/html,test">',
    '<style>@im/**/port "local.css"</style>', '<style>p{background:url("https://example.org")}</style>',
    '<div style="background:u/**/rl(//example.org)">',
])
def test_report_denies_active_markup_and_external_assets(insert):
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="html"):
        evidence_report.validate_evidence_report_document(report_document(html=_OFFLINE_HEAD + insert + _OFFLINE_END))


@pytest.mark.parametrize("remove", ["<html>", "</head>", "<body>", "</body>", "</html>", "charset", "viewport",
                                    "width=device-width", "Content-Security-Policy", "default-src 'none'"])
def test_report_requires_complete_offline_document(remove):
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="html"):
        evidence_report.validate_evidence_report_document(report_document(html=(_OFFLINE_HEAD + _OFFLINE_END).replace(remove, "")))


@pytest.mark.parametrize("unsafe", ["*", "https://site", "//site", "'unsafe-eval'", "'unsafe-inline'", "http:", "data:"])
def test_report_denies_unsafe_script_sources(unsafe):
    html = _OFFLINE_HEAD.replace("style-src", f"script-src {unsafe}; style-src") + _OFFLINE_END
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="unsafe_csp"):
        evidence_report.validate_evidence_report_document(report_document(html=html))


@pytest.mark.parametrize("policy", [
    "", "style-src 'none'", "default-src 'self'", "default-src", "default-src 'none' 'none'",
    "default-src&#xa0;'none'", "default-src&#x0b;'none'", "default-src\v'none'", "\vdefault-src 'none'",
    "default-src 'none'&#xa0;",
    *("default-src 'none'; " + clause for clause in [
        "img-src https:", "img-src example.org", "style-src 'self'", "connect-src 'self'", "img-src *",
        "script-src 'unsafe-inline'", "foo-src 'none'", "style-src 'none' 'unsafe-inline'", "img-src 'none' data:",
        "img-src", "style-src 'none'; style-src 'unsafe-inline'", "font-src blob:", "font-src http:",
        "worker-src ws:", "media-src wss:", "img-src data:,", r"img-src d\ata:", "base-uri data:",
    ]),
])
def test_report_requires_offline_csp_allowlist(policy):
    head = _OFFLINE_HEAD.replace("default-src 'none'; style-src 'unsafe-inline'", policy)
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="csp"):
        evidence_report.validate_evidence_report_document(report_document(html=head + _OFFLINE_END))


def test_report_requires_exact_csp_http_equiv():
    head = _OFFLINE_HEAD.replace("Content-Security-Policy", " content-security-policy")
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="missing_csp"):
        evidence_report.validate_evidence_report_document(report_document(html=head + _OFFLINE_END))


@pytest.mark.parametrize("insert", [
    "<svg><style>path{fill:red}</style></svg>",
    "<svg><foreignObject><style>p{color:red}</style></foreignObject></svg>",
    "<math><style>mi{color:red}</style></math>",
])
def test_report_forbids_style_elements_in_foreign_content(insert):
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="forbidden_foreign_style"):
        evidence_report.validate_evidence_report_document(report_document(html=_OFFLINE_HEAD + insert + _OFFLINE_END))


@pytest.mark.parametrize("insert", [
    '<style>p{content:"/*"; background:url("https://example.org/x.png"); content:"*/"}</style>',
    '<style>p{background:image-set("https://example.org/x.png" 1x)}</style>',
    '<style>p{background:image-set(url("plot.png") 1x)}</style>',
    '<style>p{background:image-set(plot.png 1x)}</style>',
    '<style>p{background:image-set(url(#icon) 1x, "plot.png" 2x)}</style>',
    """<style>p{background:image-set('#a' 1x, '../x.png' 2x)}</style>""",
    """<style>p{background:url('plot.png')}</style>""",
    '<style>p{background:url(data:image/svg+xml;base64,AA)}</style>',
    '<style>p{background:url(data:text/html;base64,AA)}</style>',
    '<style>p{background:url(//example.org)}</style>', '<style>@import "local.css"</style>',
    r'<style>p{background:u\72l(./x.png)}</style>', '<style>/* unclosed</style>',
    """<style>p{content:'unclosed}</style>""", '<style>p{content:"unclosed}</style>',
    '<svg><style>body{background:url(&#x68;ttps://example.org/x.png)}</style></svg>',
    '<svg><rect fill="url(palette.svg#series)"/></svg>',
    '<svg><rect filter="url(https://example.org/f.svg#x)"/></svg>',
    '<svg><path stroke="&#x55;RL(https://example.org/p.svg#g)"/></svg>',
    '<svg><path mask="u&#x09;rl(mask.svg#m)"/></svg>',
    r'<svg><path marker-end="u\72l(arrow.svg#a)"/></svg>',
    """<svg><path cursor="image-set('pointer.png' 1x)"/></svg>""",
    '<math><style>body{background:&#x75;rl(plot.png)}</style></math>',
    '<style>p{content:"a</foo>b";background:url("https://example.org/x.png")}</style>',
    '<style>p{color:red}',
    '<img src="&#x01;https://example.org/x.png">', '<img src="plot.png">', '<img src="/etc/passwd">',
    '<link rel="stylesheet" href="a.css">', '<link href="./a.css">', '<img src="../img.png">',
    '<img src="data:image/svg+xml,<svg onload=alert(1)>">', '<img src="file:///plot.png">',
    '<video poster="blob:x">', '<img src="#">', '<img src="">', '<image xlink:href="local.png">',
    '<img srcset="data:image/png;base64,AA== 1x, //example.org/x.png 2x">',
    '<img srcset="data:image/png;base64,AA==,plot.png 2x">',
    '<img srcset="data:image/png;base64 1x, plot.png 2x">',
    '<a href="data:image/png;base64,AA==">Link</a>', '<area href="d&#x09;ata:font/woff;base64,AA==">',
    '<span title="ja&#x01;vascript:run()">', '<p id="vb&#x09;script:run()">', '<summary onfocus="">',
])
def test_report_denies_local_assets_or_hidden_external_references(insert):
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="html"):
        evidence_report.validate_evidence_report_document(report_document(html=_OFFLINE_HEAD + insert + _OFFLINE_END))


def test_report_allows_embedded_images_fonts_fragments_and_citations():
    head = _OFFLINE_HEAD.replace("style-src 'unsafe-inline'", "style-src 'unsafe-inline'; img-src data:; font-src DATA:")
    head = head.replace("</style>", "svg path{fill:url(#icon)}</style>")
    body = """<style>p{content:"/* @import */";background:image-set("data:image/png;base64,AA==" 1x,url(#icon) 2x)}
    @font-face{src:url('data:font/woff2;base64,AA==')}</style>
    <img src="data:image/png;base64,AA==" srcset="data:image/png;base64,AA== 1x, data:image/jpeg;base64,AQ== 2x">
    <link rel="preload" as="image" imagesrcset="data:image/png;base64,AA== 1x, data:image/jpeg;base64,AQ== 2x">
    <svg><use href="#icon"></use><rect fill="url(#grad)"/></svg>
    <a href="https://example.com/pr/1">PR</a><a href="http://example.org">Site</a><a href="#findings">Findings</a>"""
    assert evidence_report.validate_evidence_report_document(report_document(html=head + body + _OFFLINE_END))["html"]


@pytest.mark.parametrize("insert", [
    "<code>&#47;home&#47;alice&#47;secret.py</code>",
    '<span title="&#47;home&#47;alice&#47;secret.py">Details</span>',
    '<img title="&#47;home&#47;alice&#47;secret.py"/>',
])
def test_report_checks_decoded_html_paths_for_public_audiences(insert):
    html = _OFFLINE_HEAD + insert + _OFFLINE_END
    document = report_document(html=html)
    validate = evidence_report.validate_evidence_report_document
    assert validate(document, public_audience=False)["html"] == html
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="private_path_in_public_report") as caught:
        validate(document, public_audience=True)
    assert caught.value.field == "html"


@pytest.mark.parametrize("public", [False, True])
@pytest.mark.parametrize("insert", ["<code>{}</code>", '<img title="{}"/>'])
def test_report_rejects_decoded_html_secrets_for_every_audience(insert, public):
    html = _OFFLINE_HEAD + insert.format("ghp&#95;" + "a" * 20) + _OFFLINE_END
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="leaked_secret"):
        evidence_report.validate_evidence_report_document(report_document(html=html), public_audience=public)


def test_report_checks_adjacent_decoded_chunks_through_eof():
    parser = evidence_report._OfflineHTML(public_audience=True)
    parser.feed(_OFFLINE_HEAD + "&#47;<code>home/alice/secret.py</code>" + _OFFLINE_END)
    parser.feed("&#47;")
    parser.feed("home/alice/secret.py")
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="private_path_in_public_report"):
        parser.close()


@pytest.mark.parametrize("task,extra,public", [
    (None, None, False), ("Review workspace", {}, False), ("audience: public", None, True),
    (b'{"audience":"external"}', None, True), ('{"inputs":{"public":true}}', None, True),
    (b'\xef\xbb\xbf{"audience":"external"}', None, True), ('\ufeff{"audience":"external"}', None, True),
    ('{"audience": "public", "note": "Explain audience: internal"}', None, True),
    ('{"note":"audience: public"}', None, False), ('{"public":false,"audience":"external"}', None, True),
    ('{"inputs":{"audience":"private"}}', None, False), ('{"note":"public report"}', None, False),
    ('{"task":"audience: public\\nSummarize"}', None, True),
    ('{"task":"public report","audience":"internal"}', None, False),
    ("AUDIENCE=external", None, True), ("audience=internal public report", None, False),
    ("audience: private audience=public", None, True), ("Write a public release", None, True),
    ("Audience: internal\nExplain audience: public", None, False), ("Audience: public\nAudience: internal", None, True),
    ("External summary", None, True), ("not public view", None, False), ("non-public report", None, False),
    ("no external audience", None, False), ("audience=private", {"public": True}, True),
    ("external report", {"public": False}, False), ('{"public":true}', {"audience": "internal"}, False),
    ("", {"audience": "external"}, True),
])
def test_report_audience_follows_only_frozen_directives(task, extra, public):
    assert evidence_report.public_audience_from_task(task, inputs_extra=extra) is public


@pytest.mark.parametrize("context,public", [
    ({"task_text": '{"topic":"q3"}', "goal": "Audience: public Q3 summary"}, True),
    ({"task_text": "Audience: private", "task_file": {"text": "External report"}}, True),
    ({"task_text": "public report", "goal": "Audience: internal"}, True),
    ({"task_file": {"text": "Audience: external"}, "extra": {"public": False}}, False),
    ({"extra": {"audience": "private", "public": True}}, True),
    ({key: [{"text": "Audience: public"}] for key in ("context_files", "evidence_files", "source_excerpts", "upstream")}, False),
])
def test_report_audience_combines_only_operator_fields(context, public):
    assert evidence_report.public_audience_from_initial_context(context) is public


@pytest.mark.parametrize("extra,public", [
    ({"audience": "public"}, True), ({"audience": "internal"}, False),
    ({"public": True}, True), ({"public": False}, False),
])
def test_report_frozen_audience_must_agree_with_structured_inputs(extra, public):
    audience = evidence_report.public_audience_from_input
    envelope = {"inputs_extra": extra, "public_audience": public}
    assert audience("Report", envelope) is public
    assert audience(json.dumps({"public": not public}), envelope) is public
    with pytest.raises(ValueError, match="public_audience"):
        audience("Report", {**envelope, "public_audience": not public})
    with pytest.raises(ValueError, match="public_audience"):
        audience("Report", {**envelope, "public_audience": int(public)})


@pytest.mark.parametrize("task,public", [
    (b'{"audience":"external"}', True), (b'{"inputs":{"public":true}}', True),
    ("Audience: public", True), ('{"audience":"internal"}', False),
])
def test_standalone_report_envelope_must_agree_with_task(task, public):
    audience = evidence_report.public_audience_from_input
    envelope = {"inputs_extra": {}, "public_audience": not public}
    with pytest.raises(ValueError, match="Invalid frozen leaf envelope: public_audience"):
        audience(task, envelope)
    assert audience(task, envelope, trusted_envelope=True) is (not public)
    assert audience(task, {**envelope, "public_audience": public}) is public
    assert audience("Report", envelope) is (not public)


@pytest.mark.parametrize("field", ["summary", "response", "message", "conclusion", "report", "extra", "named"])
@pytest.mark.parametrize("value,reason", [
    ("ghp_" + "a" * 20, "leaked_secret"), ("/home/alice/secret.py", "private_path_in_public_report"),
])
def test_report_checks_untruncated_summaries_even_when_shadowed(field, value, reason):
    document = {"summary": "Ready", **report_document()}
    text = "x" * MAX_SUMMARY_CHARS + " " + value
    extras = ()
    if field == "extra":
        extras = (text,)
    elif field == "named":
        extras = ("safe", (field, text))
    else:
        document[field] = text
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match=reason) as caught:
        evidence_report.validate_evidence_report_document(document, summary="Safe", extra_summaries=extras, public_audience=True)
    assert caught.value.field == ("summary" if field == "extra" else field)


@pytest.mark.parametrize("field", [
    "summary", "markdown", "html", "sources[0].id", "sources[0].reference", "sources[0].identity",
    "sources[0].coverage", "limitations[0]",
])
def test_report_redaction_covers_every_text_field_for_each_audience(field):
    def document(value):
        source = dict.fromkeys(("id", "reference", "identity", "coverage"), "safe")
        if field.startswith("sources"):
            source[field.split(".")[1]] = value
        return {"summary": value if field == "summary" else "safe", **report_document(
            markdown=value if field == "markdown" else "safe",
            html=_OFFLINE_HEAD + (value if field == "html" else "safe") + _OFFLINE_END,
            sources=[source], limitations=[value if field == "limitations[0]" else "safe"],
        )}

    validate = evidence_report.validate_evidence_report_document
    for public in (False, True):
        with pytest.raises(evidence_report.InvalidEvidenceReportError, match="leaked_secret") as caught:
            validate(document("ghp_" + "a" * 20), public_audience=public)
        assert caught.value.field == field
    for path in ("/home/alice/secret.py", "file:///Users/bob/data", "FILE:///Users/bob/data", "FILE:///tmp/data",
                 r"C:\Users\bob\secret.py", "c:/users/bob/secret.py", "C:/Users/bob/secret.py", "/root/file"):
        validate(document(path))
        with pytest.raises(evidence_report.InvalidEvidenceReportError, match="private_path_in_public_report") as caught:
            validate(document(path), public_audience=True)
        assert caught.value.field == field
    validate(document("[redacted]"), public_audience=True)


@pytest.mark.parametrize("secret", [
    "-----BEGIN RSA PRIVATE KEY-----", "glpat-" + "z" * 10, "AKIA" + "0" * 16, "Bearer " + "x" * 20,
])
def test_report_checks_explicit_summary_without_echoing_credentials(secret):
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="summary") as caught:
        evidence_report.validate_evidence_report_document(report_document(), summary=secret)
    assert caught.value.diagnostic() == {"field": "summary", "reason": "leaked_secret"}
    assert secret not in str(caught.value)
