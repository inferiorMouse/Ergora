"""Shipped workflow presets retain exact references and freeze complete resources."""

import base64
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
_REPORT_SKILL = 'ergora-evidence-report'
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


def test_catalog_closes_over_shipped_definitions_and_installs_idempotently(tmp_path):
    state = State(tmp_path / 'state')
    listed = workflows.presets_by_id()
    catalog = json.loads((_PRESETS_ROOT / 'presets.json').read_bytes())['presets']
    assert listed and listed.keys() == catalog.keys()
    assert all(not key.startswith('historical_') for item in workflows._preset_catalog().values() for key in item)
    recipes = [workflows.install_preset(state, name) for name in listed]
    for recipe in recipes:
        name = recipe['id']
        assert recipe['execution_authorized'] is False
        assert recipe['root'] == listed[name]['root']
        refs = {kind: sorted(recipe[kind], key=lambda ref: ref['id']) for kind in ('agents', 'workflows')}
        assert canonical_sha256(refs) == catalog[name]['bundle_sha256']
        assert workflows.install_preset(state, name) == recipe
    for kind in ('agent', 'workflow'):
        published = {ref['id'] for recipe in recipes for ref in recipe[f'{kind}s']}
        root = _PRESETS_ROOT / f'{kind}s'
        assert {path.name for path in root.iterdir() if path.is_dir()} == published
        assert set(root.rglob(f'{kind}.json')) == {root / name / f'{kind}.json' for name in published}


def test_bundled_manifests_isolate_read_only_leaves(tmp_path):
    state = State(tmp_path / 'state')
    for name in workflows.presets_by_id():
        recipe = workflows.install_preset(state, name)
        for ref in recipe['workflows']:
            frozen = _manifest(state, ref, tmp_path / name / ref['id'])
            checked = workflows.inspect_manifest(frozen, material=True)
            assert checked['digest'] == digest_tree(frozen)[0]
            assert checked['manifest']['root'] == ref
            for leaf in checked['composition']['instances']:
                if leaf['kind'] != 'agent':
                    continue
                assert leaf['ref'] in recipe['agents']
                permissions = leaf['permissions']
                if leaf['role'] in {'reviewer', 'inspector'}:
                    assert permissions['write'] == [] and permissions['shell'] is False and permissions['network'] == []
                if not permissions['shell']:
                    skill_names = {r['skill']['name'] for r in leaf['resources'] if r['kind'] == 'skill'}
                    assert 'ergora-workspace-navigation' not in skill_names


def _run_sync_presets(mode, *args, stderr=subprocess.PIPE):
    script = Path(__file__).resolve().parents[1] / 'scripts' / 'dev' / 'sync_presets.py'
    return subprocess.run([sys.executable, script, mode, *args], stdout=subprocess.PIPE, stderr=stderr, text=True, check=False)


def _sync_presets(mode, *args, expected=0):
    result = _run_sync_presets(mode, *args)
    assert result.returncode == expected, result.stdout + result.stderr
    return result.stdout + result.stderr


def _preset_bytes(root):
    return {path.relative_to(root): path.read_bytes() for path in root.rglob('*') if path.is_file()}


def test_preset_sync_checks_the_shipped_tree():
    _sync_presets('--check')


@pytest.mark.parametrize('body', [
    pytest.param(b'Keep the original evidence.\n\n' * 2, id='repeated-paragraph'),
    pytest.param(b'One long paragraph. ' * 700 + b'\n', id='large-skill'),
])
def test_skill_advisories_do_not_fail_sync_check(preset_copy, body):
    skill = Path('skills/ergora-evidence-report/SKILL.md')
    path = preset_copy / skill
    path.write_bytes(path.read_bytes() + b'\n' + body)
    args = ('--root', preset_copy, '--baseline', _PRESETS_ROOT)
    _sync_presets('--write', *args)
    synced = _preset_bytes(preset_copy)
    result = _run_sync_presets('--check', *args)
    assert result.returncode == 0
    assert '[ADVISORY]' in result.stderr and str(skill) in result.stderr and '[ADVISORY]' not in result.stdout
    reader, writer = os.pipe()
    os.close(reader)
    with os.fdopen(writer, 'wb') as broken:
        assert _run_sync_presets('--check', *args, stderr=broken.fileno()).returncode == 0
    assert _preset_bytes(preset_copy) == synced


def test_sync_shared_skill_advances_the_closure_and_preserves_released_installs(tmp_path, monkeypatch):
    tree = Path(shutil.copytree(_PRESETS_ROOT, tmp_path / 'presets'))
    args = ('--root', tree, '--baseline', _PRESETS_ROOT)
    shipped = _preset_bytes(tree)
    _sync_presets('--write', *args)
    assert _preset_bytes(tree) == shipped

    state = State(tmp_path / 'state')
    old = {name: workflows.install_preset(state, name) for name in workflows.presets_by_id()}
    leaf = tree / 'skills' / 'ergora-optimization-evidence' / 'SKILL.md'
    leaf.write_bytes(leaf.read_bytes() + b'\nReport the original evidence source.\n')
    dirty = _preset_bytes(tree)
    report = _sync_presets('--check', *args, expected=1)
    affected = {
        Path(kind) / ref['id'] / filename
        for preset_name in ('training-optimization-loop', 'training-optimization-fork', 'inference-optimization-loop')
        for kind, filename in [('agents', 'agent.json'), ('workflows', 'workflow.json')]
        for ref in old[preset_name][kind]
        if ref['id'] != 'ergora-blind-optimization-proposer'
    }
    affected.add(Path('presets.json'))
    assert all(path.as_posix() in report for path in affected)
    assert _preset_bytes(tree) == dirty
    _sync_presets('--write', *args)
    synced = _preset_bytes(tree)
    assert {path for path in synced if synced[path] != dirty[path]} == affected
    _sync_presets('--check', *args)
    _sync_presets('--write', *args)
    assert _preset_bytes(tree) == synced

    monkeypatch.setattr(workflows, '_PRESETS', tree)
    listed = workflows.presets_by_id()
    assert listed.keys() == old.keys()
    for name, entry in listed.items():
        current = workflows.install_preset(state, name)
        assert current['root'] == entry['root']
        if name not in ('training-optimization-loop', 'training-optimization-fork', 'inference-optimization-loop'):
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
    original = catalog['presets']['engineering-review']['bundle_sha256']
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
    assert catalog['engineering-review']['bundle_sha256'] == original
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
    assert listed and all("available_shared_skills" not in item for item in listed)
    assert main([*command, 'presets', '--skills']) == 0
    detailed = json.loads(capsys.readouterr().out)
    assert detailed == workflows.presets()
    assert listed == [{k: v for k, v in item.items() if k != "available_shared_skills"} for item in detailed]
    available = sorted(path.name for path in (_PRESETS_ROOT / "skills").iterdir() if (path / "SKILL.md").is_file())
    assert "ergora-rsi-triage" in available
    assert {"ergora-security-review", "ergora-mr-compaction", "ergora-optimization-report", "ergora-training-flow-map"} <= set(available)
    assert all(item["available_shared_skills"] == available for item in detailed)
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
    ref, = installed['agents']
    assert not (_PRESETS_ROOT / 'agents' / ref['id'] / 'skills' / _REPORT_SKILL).exists()
    materialized = agents.get(state, ref['id'], ref['version'])
    destination = Path(materialized['path']) / 'skills' / _REPORT_SKILL
    assert materialized['digest'] == ref['digest']
    assert inventory_tree(destination) == inventory_tree(shared)
    skill, = (r for r in materialized['definition']['resources'] if r['kind'] == 'skill')
    assert skill['digest'] == digest_tree(shared)[0]
    manifest = _manifest(state, installed['root'], tmp_path / 'manifest')
    _remove_definition_libraries(state)
    graph = workflows.inspect_manifest(manifest, material=True)['composition']
    leaf, = (item for item in graph['instances'] if item['kind'] == 'agent')
    assert leaf['path'] == leaf_path and leaf['role'] == role
    assert not leaf['permissions']['write'] and not leaf['permissions']['shell'] and not leaf['permissions']['network']
    prepared = workflows.prepare_input_from_manifest(
        manifest, leaf_path, b'Analyze the supplied evidence and retain unknown facts.', tmp_path / 'input', graph['grant']['limits']['material_bytes'],
    )
    actual = workflows.inspect_input(Path(prepared['path']), material=True)
    assert actual['composition'] == graph
    assert all(resource['text'] in actual['prompt'] for resource in leaf['resources'])
    assert {source['instance'] for resource in leaf['resources'] for source in resource['sources']} == {'root', leaf_path}


@pytest.mark.parametrize('preset, leaf, skill', [
    ('training-optimization-loop', 'root/execute', 'ergora-training-flow-map'),
    ('evidence-report', 'root/author', 'ergora-optimization-report'),
    ('engineering-review', 'root/correctness', 'ergora-security-review'),
    ('dev-loop', 'root/develop', 'ergora-mr-compaction'),
    ('dev-loop', 'root/review/structure-and-quality', 'ergora-mr-compaction'),
])
def test_opt_in_skill_is_frozen_only_on_selected_leaf(tmp_path, preset, leaf, skill):
    state = State(tmp_path / 'state')
    root = workflows.install_preset(state, preset)['root']
    definition = workflows.get(state, root['id'], root['version'])['definition']
    grant = {'schema_version': 1, 'permissions': definition['permissions'], 'limits': definition['limits']}
    stage, manifest = tmp_path / 'skills', tmp_path / 'manifest'
    workflows.stage_leaf_skills(stage, {leaf: [skill]}, indexed_leaves={leaf})
    workflows.prepare_manifest(state.root, root['id'], root['version'], grant, manifest, leaf_skill_root=stage)
    entry = stage / skill / 'SKILL.md'
    entry.write_bytes(entry.read_bytes() + b'\n')
    with pytest.raises(ValueError, match=skill):
        workflows.prepare_manifest(state.root, root['id'], root['version'], grant, tmp_path / 'changed', leaf_skill_root=stage)
    shutil.rmtree(stage)
    graph = workflows.inspect_manifest(manifest, material=True)['composition']
    source = _PRESETS_ROOT / 'skills' / skill
    body = (source / 'SKILL.md').read_text(encoding='utf-8')
    selected, = (node for node in graph['instances'] if body in node.get('prompt', ''))
    assert selected['path'] == leaf
    attached, = (r for r in selected['resources'] if r['kind'] == 'skill' and r['skill']['name'] == skill)
    assert attached['digest'] == digest_tree(source)[0]
    def _declared_agent_permissions(defn, prefix='root'):
        perms = {}
        for node in defn['nodes']:
            ref = node.get('ref')
            if not isinstance(ref, dict):
                continue
            child_path = f"{prefix}/{node['id']}"
            if ref['kind'] == 'agent':
                perms[child_path] = node['permissions']
            elif ref['kind'] == 'workflow':
                child_defn = workflows.get(state, ref['id'], ref['version'])['definition']
                perms.update(_declared_agent_permissions(child_defn, child_path))
        return perms
    declared = _declared_agent_permissions(definition)
    assert {node['path']: node['permissions'] for node in graph['instances'] if node['kind'] == 'agent'} == declared
    if skill == 'ergora-optimization-report':
        template = 'optimization-report-template.md'
        frozen, = manifest.rglob(template)
        assert frozen.read_bytes() == (_PRESETS_ROOT / 'skills' / skill / 'references' / template).read_bytes()
    if skill != 'ergora-training-flow-map':
        return
    original = {"baseline": {"raw_sha256": "a" * 64}, "source": {"source_sha256": "b" * 64}}
    task = json.dumps(original).encode()
    prepared = workflows.prepare_input_from_manifest(manifest, leaf, task, tmp_path / "input", graph["grant"]["limits"]["material_bytes"])
    assert workflows.inspect_input(Path(prepared['path']), material=True)['prompt'].endswith(task.decode())
    response = json.dumps({"schema_version": 1, "kind": "training-flow-map", "map": "source map",
                           "baseline_sha256": original["baseline"]["raw_sha256"],
                           "source_sha256": original["source"]["source_sha256"]})
    digest = sha256(task).hexdigest()
    parsed = flow_map.validate_flow_map_payload(original, {"artifacts": {"response": response}},
                                                expected_task_sha256=digest, producer_task_sha256=digest, producer=root)
    assert parsed["map"] == "source map"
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


@pytest.mark.parametrize('name', [
    'ergora-pretraining-reviewer', 'ergora-posttraining-reviewer',
    'ergora-root-cause-diagnosis', 'ergora-design-rfc-review', 'ergora-mr-compaction',
])
def test_shared_skill_materializes_all_published_files(name, tmp_path):
    skill = _PRESETS_ROOT / 'skills' / name
    assert skills.metadata(skill)['name'] == name
    workflows.stage_leaf_skills(tmp_path / 'staged', {'root/review': [name]}, indexed_leaves={'root/review'})
    entry, = (tmp_path / 'staged').rglob('SKILL.md')
    assert not entry.is_symlink() and not entry.stat().st_mode & 0o111
    assert inventory_tree(entry.parent) == inventory_tree(skill)


@pytest.fixture
def template_forge(tmp_path):
    state = State(tmp_path / 'state')
    recipe = workflows.install_preset(state, 'template-forge')
    manifest = _manifest(state, recipe['root'], tmp_path / 'manifest')
    return state, recipe, manifest


def test_template_forge_freezes_one_root_method_and_stage2_workspace_loop(template_forge):
    state, recipe, manifest = template_forge
    root = recipe['root']
    assert (recipe['runtime'], root['id']) == ('workspace-loop', _FORGE_ROOT)
    assert workflows.presets_by_id()['template-forge']['revise_from'] == 'root/author-and-pack'
    assert recipe['workflows'] == [root]
    shared = _PRESETS_ROOT / 'skills' / _FORGE_ROOT
    assert skills.metadata(shared)['name'] == _FORGE_ROOT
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
    ws_perms = {'read': ['workspace', 'definitions'], 'write': ['workspace'], 'shell': True, 'network': ['web_search']}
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
    for leaf, agent_id in (
        (author, 'ergora-template-author'),
        (audit, 'ergora-template-stress-auditor'),
    ):
        assert leaf['ref'] == workflows.preset_reference(_PRESETS_ROOT, 'agent', agent_id)
        method, = (r for r in leaf['resources'] if r['id'] == 'ergora-template-forge-skill')
        assert any(r['id'] == 'ergora-workspace-navigation-skill' for r in leaf['resources']) is (leaf is author)
        origin, = method['sources']
        assert origin['instance'] == 'root' and origin['definition'] == root
        assert leaf['material_bytes'] == len(leaf['prompt'].encode())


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
    limit = graph['grant']['limits']['material_bytes']
    port_request, prompt = workflows.compile_input(graph, path, payload, limit, input_origin='workflow-port')
    assert port_request["shared_task_bytes"] == len(payload)
    assert payload in prompt
    assert all(resource["text"].encode() in prompt for instance in graph["instances"]
               if instance["path"] == path for resource in instance["resources"])
    with pytest.raises(workflows.PromptCapacityError, match='exceeds the input byte limit'):
        workflows.compile_input(graph, path, payload, len(payload), input_origin='workflow-port')

    # A single selected leaf can consume the same supplied prerequisites without running a sibling.
    run_id = '1' * 32
    source = tmp_path / f'{run_id}.input'
    workflows.prepare_input_from_manifest(manifest, path, payload, source, limit,
                                          inventory_root=tmp_path, manifest_digest=checked['digest'])
    selected = workflows.inspect_input(source, material=True)
    raw = (_PRESETS_ROOT / _FORGE_METHOD).read_bytes()
    assert selected['request']['instance'] == path and selected['prompt'].endswith(payload.decode())
    assert raw in selected['prompt'].encode()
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
        assert content not in selected['prompt']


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
    assert workflows.library(state.root).lookup(_FORGE_ROOT, definition['version']) is None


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


@pytest.mark.parametrize(('preset', 'workflow', 'contract'), [
    ('engineering-review', tiering.FULL_WORKFLOW_ID, 'engineering-review-v1'),
    ('engineering-review', tiering.COMPACT_WORKFLOW_ID, 'engineering-review-v1'),
    ('engineering-review', tiering.TRIAGED_WORKFLOW_ID, 'engineering-review-v1'),
    ('evidence-report', 'ergora-evidence-report', 'evidence-report-v1'),
])
def test_preset_leaf_response_contracts(tmp_path, preset, workflow, contract):
    state = State(tmp_path / 'home')
    recipe = workflows.install_preset(state, preset)
    root = next(ref for ref in recipe['workflows'] if ref['id'] == workflow)
    frozen = _manifest(state, root, tmp_path / 'manifest')
    graph = workflows.inspect_manifest(frozen, material=True)['composition']
    leaves = _scheduler.extract_leaves(graph)
    assert leaves and {leaf['path'] for leaf in leaves} == {
        node['path'] for node in graph['instances'] if node['kind'] == 'agent'
    }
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
    assert installed['root']['id'] == 'ergora-orthogonal-review'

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
    expected_leaves = {
        'root/architecture': 'ergora-architecture-reviewer',
        'root/code-quality': 'ergora-code-quality-reviewer',
        'root/correctness': 'ergora-correctness-quality-reviewer',
        'root/test-quality': 'ergora-test-quality-reviewer',
    }
    assert set(dag.members) == set(expected_leaves) == set(dag.terminal_sources())
    assert all(not predecessors for predecessors in dag.predecessors.values())
    expected_gemini = {'tool': 'antigravity-cli', 'model': 'gemini-4-neon-high', 'effort': 'high'}
    expected_astra_xhigh = {'tool': 'codex', 'model': 'gpt-6.3-astra', 'reasoning_effort': 'xhigh'}
    expected_backends = {
        'root/architecture': expected_gemini,
        'root/code-quality': expected_gemini,
        'root/correctness': expected_astra_xhigh,
        'root/test-quality': expected_astra_xhigh,
    }
    for path, agent_id in expected_leaves.items():
        leaf = dag.members[path]
        assert leaf['ref'] == workflows.preset_reference(_PRESETS_ROOT, 'agent', agent_id)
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
        assert all(resource['text'] in prompt for resource in leaf['resources'])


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
    assert (recipe['runtime'], root['id']) == ('workspace-loop', 'ergora-dev-loop')
    assert workflows.presets_by_id()['dev-loop']['revise_from'] == 'root/develop'
    compact_ref = workflows.preset_reference(_PRESETS_ROOT, 'workflow', 'ergora-orthogonal-review-compact')
    assert recipe['workflows'] == [compact_ref, root]

    manifest = _manifest(state, root, tmp_path / 'manifest')
    _remove_definition_libraries(state)

    checked = workflows.inspect_manifest(manifest, material=True)
    by_path = {node['path']: node for node in checked['composition']['instances']}
    workflow = by_path['root']
    develop = by_path['root/develop']
    review_wf = by_path['root/review']
    struct_rev = by_path['root/review/structure-and-quality']
    corr_rev = by_path['root/review/correctness-and-tests']
    task = {'input': 'task'}
    dev_output = {'node': 'develop', 'output': 'result'}
    assert workflow['ref'] == root
    assert workflow['outputs'] == {'develop': dev_output, 'result': {'node': 'review', 'output': 'result'}}
    assert (develop['path'], develop['role'], develop['depends_on']) == ('root/develop', 'implementer', [])
    assert develop['inputs'] == {'task': task}
    assert (review_wf['kind'], review_wf['ref'], review_wf['depends_on']) == ('workflow', compact_ref, ['root/develop'])
    assert review_wf['inputs'] == {'task': {'fields': {'task': task, 'develop': dev_output}}}
    assert (struct_rev['role'], struct_rev['review_requirement'], struct_rev['response_contract']) == (
        'reviewer', 'required', 'engineering-review-v1',
    )
    assert (corr_rev['role'], corr_rev['review_requirement'], corr_rev['response_contract']) == (
        'reviewer', 'required', 'engineering-review-v1',
    )
    assert recipe['agents'] == [develop['ref'], struct_rev['ref'], corr_rev['ref']]
    assert len({develop['ref']['digest'], struct_rev['ref']['digest'], corr_rev['ref']['digest']}) == 3

    ws_perms = {'read': ['workspace', 'definitions'], 'write': ['workspace'], 'shell': True, 'network': []}
    ro_perms = {'read': ['workspace', 'definitions'], 'write': [], 'shell': False, 'network': []}
    assert workflow['permissions'] == ws_perms
    assert develop['permissions'] == ws_perms
    assert review_wf['permissions'] == ro_perms
    assert struct_rev['permissions'] == ro_perms
    assert corr_rev['permissions'] == ro_perms

    expected_gemini = {'tool': 'antigravity-cli', 'model': 'gemini-4-neon-high', 'effort': 'high'}
    expected_astra_exec_min = {'tool': 'codex', 'model': 'gpt-6.3-astra', 'reasoning_effort': 'high'}
    expected_astra_exec = {**expected_astra_exec_min, 'sandbox': 'current-container'}
    expected_astra_rev = {'tool': 'codex', 'model': 'gpt-6.3-astra', 'reasoning_effort': 'xhigh'}
    for leaf, agent_id, expected_req, expected_min in (
        (develop, 'ergora-dev-implementer', expected_astra_exec, expected_astra_exec_min),
        (struct_rev, 'ergora-structure-quality-reviewer', expected_gemini, expected_gemini),
        (corr_rev, 'ergora-correctness-test-reviewer', expected_astra_rev, expected_astra_rev),
    ):
        assert leaf['ref'] == workflows.preset_reference(_PRESETS_ROOT, 'agent', agent_id)
        assert leaf['backend_request'] == expected_req
        assert leaf['invocation_minimum'] == expected_min
        assert leaf['material_bytes'] == len(leaf['prompt'].encode())

        embedded = _PRESETS_ROOT / 'agents' / agent_id / 'skills' / agent_id
        attached = {r['skill']['name']: r for r in leaf['resources'] if r['kind'] == 'skill'}
        assert set(attached) == ({agent_id, 'ergora-workspace-navigation'} if leaf is develop else {agent_id})
        assert attached[agent_id]['digest'] == digest_tree(embedded)[0]
        assert attached[agent_id]['instruction_sha256'] == sha256((embedded / 'SKILL.md').read_bytes()).hexdigest()

    # Scoped port compilation & frozen Task MCP resource scope work cleanly for all leaves.
    for path, port, fill in (
        ('root/develop', {'task': 'Add currency formatting via canonical helper.'}, '2'),
        ('root/review/structure-and-quality', {'task': 'Add currency formatting.', 'develop': {'summary': 'Done', 'artifacts': {'response': 'HEAD ok'}}}, '3'),
        ('root/review/correctness-and-tests', {'task': 'Add currency formatting.', 'develop': {'summary': 'Done', 'artifacts': {'response': 'HEAD ok'}}}, '4'),
    ):
        payload = json.dumps(port, separators=(',', ':')).encode()
        run_id = fill * 32
        source = tmp_path / f'{run_id}.input'
        workflows.prepare_input_from_manifest(
            manifest, path, payload, source, checked['composition']['grant']['limits']['material_bytes'],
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
    leaf_skill_root = tmp_path / 'leaf-skills'
    review_leaves = ['root/review/structure-and-quality', 'root/review/correctness-and-tests']
    workflows.stage_leaf_skills(
        leaf_skill_root,
        {'root/develop': ['ergora-root-cause-diagnosis'], **{p: ['ergora-root-cause-diagnosis'] for p in review_leaves}},
        indexed_leaves={'root/develop', *review_leaves},
    )
    definition = workflows.get(state, root['id'], root['version'])['definition']
    grant = {'schema_version': 1, 'permissions': definition['permissions'], 'limits': definition['limits']}
    manifest = tmp_path / 'manifest'
    workflows.prepare_manifest(
        state.root, root['id'], root['version'], grant, manifest, leaf_skill_root=leaf_skill_root,
    )
    _remove_definition_libraries(state)

    checked = workflows.inspect_manifest(manifest, material=True)
    agent_leaves = [node for node in checked['composition']['instances'] if node['kind'] == 'agent']
    assert [node['path'] for node in agent_leaves] == ['root/develop', *review_leaves]
    for leaf in agent_leaves:
        assert leaf['material_bytes'] == len(leaf['prompt'].encode())
        attached_skills = {r['id']: r for r in leaf['resources'] if r['kind'] == 'skill'}
        assert 'ergora-root-cause-diagnosis' in attached_skills

    run_id = '2' * 32
    source = tmp_path / f'{run_id}.input'
    workflows.prepare_input_from_manifest(
        manifest, 'root/review/correctness-and-tests', b'{"task":"Audit fix","develop":{"summary":"fixed"}}',
        source, grant['limits']['material_bytes'], inventory_root=tmp_path, manifest_digest=checked['digest'],
    )
    selected = workflows.inspect_input(source, material=True)
    scope = tmp_path / f'{run_id}.scope.json'
    frozen = mcp_scope.freeze(selected, run_id, scope)
    view = mcp_view.ResourceView.load(scope, frozen['sha256'])
    rca_digest = digest_tree(shared_rca)[0]
    assert view.read(f'definitions/shared-skills/ergora-root-cause-diagnosis/{rca_digest}/SKILL.md')['content'].encode() == rca_raw


def test_training_optimization_fork_freezes_three_leaf_blind_fork_and_contract(tmp_path):
    from ergora.autopilot.state import _projections

    assert workflows.LEAF_PROJECTION_MODES == _projections.PROJECTION_MODES
    listed = workflows.presets_by_id()
    fork_meta = listed['training-optimization-fork']
    assert fork_meta['runtime'] == 'optimization-loop'
    assert fork_meta['revise_from'] == 'root/calibrate'
    assert fork_meta['trial_roles'] == {'writer': 'root/calibrate', 'reviewer': 'root/review'}
    assert fork_meta['leaf_projections'] == {
        'root/propose': 'blind_problem_brief',
        'root/calibrate': 'lead_calibration',
        'root/review': 'reviewer_factual_manifest',
    }
    # The blind projection applies only to the fork.
    loop = listed['training-optimization-loop']
    assert loop['leaf_projections'] == {'root/review': 'reviewer_factual_manifest'}
    assert loop['trial_roles'] == {'writer': 'root/execute', 'reviewer': 'root/review'}
    assert loop['revise_from'] == 'root/execute'

    state = State(tmp_path / 'fork-state')
    recipe = workflows.install_preset(state, 'training-optimization-fork')
    assert workflows.install_preset(state, 'training-optimization-fork') == recipe
    root = recipe['root']
    assert (recipe['runtime'], root['id']) == ('optimization-loop', 'ergora-training-optimization-fork')
    assert recipe['workflows'] == [root]

    fork_skill_dir = _PRESETS_ROOT / 'workflows' / 'ergora-training-optimization-fork' / 'skills' / 'ergora-optimization-fork'
    assert skills.metadata(fork_skill_dir)['name'] == 'ergora-optimization-fork'
    manifest = _manifest(state, root, tmp_path / 'manifest')
    _remove_definition_libraries(state)
    checked = workflows.inspect_manifest(manifest, material=True)
    workflow, propose, calibrate, review = checked['composition']['instances']
    assert checked['composition']['trial_roles'] == fork_meta['trial_roles']
    assert workflow['ref'] == root
    assert (propose['path'], propose['role'], propose['depends_on']) == ('root/propose', 'experiment-planner', [])
    assert (calibrate['path'], calibrate['role'], calibrate['depends_on']) == ('root/calibrate', 'implementer', ['root/propose'])
    assert (review['path'], review['role'], review['review_requirement'], review['depends_on']) == (
        'root/review', 'reviewer', 'required', ['root/calibrate'],
    )
    for actor in (propose, calibrate, review):
        assert actor['material_bytes'] == len(actor['prompt'].encode())
        names = {r['skill']['name'] for r in actor['resources'] if r['kind'] == 'skill'}
        assert ('ergora-training-flow-map' in names) == (actor is calibrate)
    assert propose['ref']['id'] == 'ergora-blind-optimization-proposer'
    assert calibrate['ref']['id'] == 'ergora-optimization-executor'
    for actor in (calibrate, review):
        task = b'Check remote results.'
        request, compiled = workflows.compile_input(checked['composition'], actor['path'], task, 190_000)
        assert request['prompt_bytes'] == len(compiled)
        assert compiled.endswith(task)
    assert review['ref']['id'] == 'ergora-measurement-reviewer'
    expected_gemini_xhigh = {'tool': 'antigravity-cli', 'model': 'gemini-4-neon-xhigh', 'effort': 'xhigh'}
    expected_gemini_high = {'tool': 'antigravity-cli', 'model': 'gemini-4-neon-high', 'effort': 'high'}
    expected_astra_exec_min = {'tool': 'codex', 'model': 'gpt-6.3-astra', 'reasoning_effort': 'high'}
    expected_astra_exec = {**expected_astra_exec_min, 'sandbox': 'current-container'}
    assert propose['backend_request'] == propose['invocation_minimum'] == expected_gemini_xhigh
    assert calibrate['backend_request'] == expected_astra_exec
    assert calibrate['invocation_minimum'] == expected_astra_exec_min
    for actor in (propose, calibrate, review):
        assert any(r['id'] == 'ergora-workspace-navigation-skill' for r in actor['resources']) is (actor is calibrate)
    assert review['backend_request'] == review['invocation_minimum'] == expected_gemini_high
    assert propose['permissions'] == {'read': ['definitions'], 'write': [], 'shell': False, 'network': []}
    assert calibrate['permissions'] == {
        'read': ['workspace', 'definitions'], 'write': ['workspace'], 'shell': True, 'network': ['web_search'],
    }
    assert review['permissions'] == {
        'read': ['workspace', 'definitions'], 'write': [], 'shell': False, 'network': [],
    }
    assert all(r['kind'] != 'context' for r in propose['resources'])
    assert workflows.preset_leaf_projections_for_root(root) == fork_meta['leaf_projections']
    assert workflows.preset_leaf_projections_for_preset('training-optimization-fork') == fork_meta['leaf_projections']
    assert workflows.preset_leaf_projections_for_preset('ergora-training-optimization-fork') is None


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


@pytest.mark.parametrize('mutation', [
    'empty', 'unknown-leaf', 'bad-mode', 'non-reviewer-factual', 'workspace-read-on-blind',
    'write-on-blind', 'workflow-context-resource-on-blind', 'agent-context-resource-on-blind',
])
def test_preset_leaf_projections_validation_fails_closed(tmp_path, preset_copy, mutation):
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
    with pytest.raises(ValueError):
        workflows.presets()
    with pytest.raises(ValueError):
        workflows.install_preset(state, 'training-optimization-fork')
    assert all(not library.exists() for library in _definition_libraries(state))


def test_troubleshoot_loop_shares_diagnosis_without_a_separate_planner_or_pre_edit_view(tmp_path):
    from ergora.autopilot.coordination import engine
    from ergora.configuration import projects

    state = State(tmp_path / 'troubleshoot-state')
    recipe = workflows.install_preset(state, 'troubleshoot-loop')
    assert workflows.install_preset(state, 'troubleshoot-loop') == recipe
    root = recipe['root']
    assert (recipe['runtime'], root['id']) == ('workspace-loop', 'ergora-troubleshoot-loop')
    assert workflows.presets_by_id()['troubleshoot-loop']['revise_from'] == 'root/develop'
    compact_ref = workflows.preset_reference(_PRESETS_ROOT, 'workflow', 'ergora-orthogonal-review-compact')
    assert recipe['workflows'] == [compact_ref, root]

    manifest = _manifest(state, root, tmp_path / 'manifest')
    _remove_definition_libraries(state)
    checked = workflows.inspect_manifest(manifest, material=True)
    by_path = {node['path']: node for node in checked['composition']['instances']}
    workflow = by_path['root']
    develop = by_path['root/develop']
    review_wf = by_path['root/review']
    struct_rev = by_path['root/review/structure-and-quality']
    corr_rev = by_path['root/review/correctness-and-tests']
    assert workflow['ref'] == root and 'stop_on' not in checked['composition']
    assert (develop['path'], develop['role'], develop['depends_on']) == ('root/develop', 'implementer', [])
    assert (review_wf['kind'], review_wf['ref'], review_wf['depends_on']) == ('workflow', compact_ref, ['root/develop'])
    assert (struct_rev['role'], struct_rev['review_requirement']) == ('reviewer', 'required')
    assert (corr_rev['role'], corr_rev['review_requirement']) == ('reviewer', 'required')
    assert not struct_rev.get('min_start_seconds') and not corr_rev.get('min_start_seconds')
    ro_perms = {'read': ['workspace', 'definitions'], 'write': [], 'shell': False, 'network': []}
    ws_perms = {'read': ['workspace', 'definitions'], 'write': ['workspace'], 'shell': True, 'network': ['web_search']}
    assert develop['permissions'] == ws_perms
    assert struct_rev['permissions'] == ro_perms and corr_rev['permissions'] == ro_perms

    expected_gemini = {'tool': 'antigravity-cli', 'model': 'gemini-4-neon-high', 'effort': 'high'}
    expected_astra_exec_min = {'tool': 'codex', 'model': 'gpt-6.3-astra', 'reasoning_effort': 'high'}
    expected_astra_exec = {**expected_astra_exec_min, 'sandbox': 'current-container'}
    expected_astra_rev = {'tool': 'codex', 'model': 'gpt-6.3-astra', 'reasoning_effort': 'xhigh'}
    for leaf, agent_id, expected_req, expected_min in (
        (develop, 'ergora-dev-implementer', expected_astra_exec, expected_astra_exec_min),
        (struct_rev, 'ergora-structure-quality-reviewer', expected_gemini, expected_gemini),
        (corr_rev, 'ergora-correctness-test-reviewer', expected_astra_rev, expected_astra_rev),
    ):
        assert leaf['ref']['id'] == agent_id
        assert leaf['backend_request'] == expected_req
        assert leaf['invocation_minimum'] == expected_min
        assert leaf['material_bytes'] == len(leaf['prompt'].encode())
        diagnosis = [r for r in leaf['resources'] if r['id'] == 'ergora-root-cause-diagnosis-skill']
        assert len(diagnosis) == 1
        assert diagnosis[0]['text'] in leaf['prompt']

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
    assert admitted['initial_context']['workspace_baseline_head'] == head
    assert 'repo_view' not in admitted['initial_context']
    routes = {r['path']: r for r in admitted['admission']['routes']}
    assert routes.keys() == {'root/develop', 'root/review/structure-and-quality', 'root/review/correctness-and-tests'}
    assert routes['root/develop']['tool'] == 'codex'
    assert routes['root/develop']['model'] == 'gpt-6.3-astra'
    assert routes['root/develop']['effective_effort'] == 'high'
    assert routes['root/review/structure-and-quality']['tool'] == 'antigravity-cli'
    assert routes['root/review/structure-and-quality']['model'] == 'gemini-4-neon-high'
    assert routes['root/review/correctness-and-tests']['tool'] == 'codex'
    assert routes['root/review/correctness-and-tests']['model'] == 'gpt-6.3-astra'
    assert routes['root/review/correctness-and-tests']['effective_effort'] == 'xhigh'
    assert routes['root/develop']['mode'] == 'workspace-task-mcp'
    assert routes['root/review/structure-and-quality']['mode'] == 'task-mcp'
    assert routes['root/review/correctness-and-tests']['mode'] == 'task-mcp'

    run_dir, loaded = _store.load_run_state(run_state, admitted['run_id'])
    leaves_by_path = {leaf['path']: leaf for leaf in loaded['leaves']}
    for review_path in ('root/review/structure-and-quality', 'root/review/correctness-and-tests'):
        _, rev_view = _views.leaf_read_grants(run_dir, loaded, leaves_by_path[review_path], verify=False)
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
    ('link', 'missing Skill file'),
    ('asset', 'missing Skill file'), ('nested', 'missing Skill file'), ('command', 'missing Skill file'),
])
def test_skill_hygiene_rejects_invalid_updates(preset_copy, damage, error):
    skill = preset_copy / 'skills' / 'ergora-mr-compaction' / 'SKILL.md'
    raw = skill.read_bytes()
    skill.write_bytes({
        'crlf': raw.replace(b'\n', b'\r\n'), 'newline': raw.rstrip(),
        'frontmatter': raw.replace(b'description:', b'other:'), 'link': raw + b'[missing](./guide.md)\n',
        'asset': raw + b'`assets/template.md`\n', 'nested': raw + b'`docs/guide.md`\n',
        'command': raw + b'`scripts/missing.py --verify`\n',
    }[damage])
    assert error in _sync_presets('--check', '--base', 'HEAD', '--root', preset_copy, expected=2)


def test_large_heading_free_skill_rewrite_preserves_resource_closure(tmp_path, preset_copy):
    body = b'Compare each candidate with the same workload.\n\n' * 400
    for relative in ('skills/ergora-optimization-evidence',
                     'agents/ergora-optimization-executor/skills/ergora-optimization-executor'):
        path = preset_copy / relative / 'SKILL.md'
        path.write_bytes(path.read_bytes().split(b'\n---\n', 1)[0] + b'\n---\n' + body)
    args = ('--root', preset_copy, '--baseline', _PRESETS_ROOT)
    _sync_presets('--check', *args, expected=1)
    _sync_presets('--write', *args)
    output = _sync_presets('--check', '--diagnostics', *args)
    sizes = json.loads(output.splitlines()[-1])
    assert 0 < sizes['repeated_paragraph_bytes'] < sizes['skill_bytes']
    state = State(tmp_path / 'state')
    root = workflows.install_preset(state, 'training-optimization-loop')['root']
    frozen = _manifest(state, root, tmp_path / 'manifest')
    graph = workflows.inspect_manifest(frozen, material=True)['composition']
    for leaf in (node for node in graph['instances'] if node['kind'] == 'agent'):
        request, prompt = workflows.compile_input(graph, leaf['path'], b'Check', graph['grant']['limits']['material_bytes'])
        assert request['prompt_bytes'] == len(prompt)
        assert all(r['text'].encode() in prompt for r in leaf['resources'])


def test_optimization_executor_optional_references_are_on_demand_and_validated(tmp_path, preset_copy):
    state = State(tmp_path / 'opt-ref-state')
    recipe = workflows.install_preset(state, 'training-optimization-loop')
    manifest = _manifest(state, recipe['root'], tmp_path / 'manifest')
    _remove_definition_libraries(state)
    checked = workflows.inspect_manifest(manifest, material=True)
    executor = next(inst for inst in checked['composition']['instances'] if inst['path'] == 'root/execute')
    assert executor['permissions']['network'] == ['web_search']
    assert 'ergora-training-flow-map' in {r['skill']['name'] for r in executor['resources'] if r['kind'] == 'skill'}
    assert executor['material_bytes'] == len(executor['prompt'].encode())
    skill_dir = _PRESETS_ROOT / 'agents' / 'ergora-optimization-executor' / 'skills' / 'ergora-optimization-executor'
    opt_refs = skills.metadata(skill_dir)['optional_references']
    assert opt_refs
    for rel in opt_refs:
        card = (skill_dir / rel).read_text(encoding='utf-8')
        assert card not in executor['prompt']

    run_id = '9' * 32
    prepared = tmp_path / f'{run_id}.input'
    workflows.prepare_input_from_manifest(
        manifest, 'root/execute', b'{"goal":"Optimize step time"}', prepared, checked['composition']['grant']['limits']['material_bytes'],
        inventory_root=tmp_path, manifest_digest=checked['digest'],
    )
    scope_path = tmp_path / f'{run_id}.scope.json'
    frozen = mcp_scope.freeze(
        workflows.inspect_input(prepared, material=True), run_id, scope_path, max_response_bytes=9_216,
    )
    scope_doc = json.loads(scope_path.read_text(encoding='utf-8'))
    view = mcp_view.ResourceView.load(scope_path, frozen['sha256'])
    # Follow pagination across Antigravity's 9,216-byte response ceiling and verify every declared URI.
    listed, offset = [], 0
    while offset is not None:
        page = view.list(offset=offset)
        listed.extend(page['files'])
        offset = page['next_offset']
    opt_entries = [item for item in listed if item.get('optional_reference') is True]
    expected_prefix = f"definitions/agent/ergora-optimization-executor/{executor['ref']['version']}/skills/ergora-optimization-executor/"
    assert {item['uri'] for item in opt_entries} == {expected_prefix + rel for rel in opt_refs}
    assert all(item['inlined_in_prompt'] is False for item in opt_entries)
    # Zero optional references read still satisfies verify_reads() cleanly.
    verified = mcp_audit.verify_reads(scope_doc, b'')
    assert verified['attachments'] == {}
    assert 'optional_references_read' not in verified

    # Optional resources remain digest-bound and use the same file encoding.
    sync_args = ('--check', '--root', preset_copy, '--baseline', _PRESETS_ROOT)
    card_copy = preset_copy / 'agents' / 'ergora-optimization-executor' / 'skills' / 'ergora-optimization-executor' / opt_refs[0]
    original = card_copy.read_bytes()
    card_copy.write_bytes(original.replace(b'\n', b'\r\n'))
    assert 'LF only' in _sync_presets(*sync_args, expected=2)
    card_copy.write_bytes(original.rstrip(b'\n'))
    assert 'trailing newline' in _sync_presets(*sync_args, expected=2)
    card_copy.write_bytes(('界' * 4000 + '\n').encode())
    _sync_presets(*sync_args, expected=1)
    _sync_presets('--write', *sync_args[1:])
    _sync_presets(*sync_args)
    card_copy.unlink()
    assert 'missing declared optional reference' in _sync_presets(*sync_args, expected=2)


_OFFLINE_HEAD = """<html><head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<style>body {color: navy}</style></head><body>"""
_OFFLINE_END = "</body></html>"


def test_html_dependencies_are_lazy_at_startup_and_for_plain_text(source_interpreter):
    script = """
import sys
from ergora.interfaces import cli
from ergora.definitions import evidence_report
from ergora.improvement import research
assert research.text_content(b'plain text') == 'plain text'
evidence_report.validate_evidence_report_document({"artifacts": {"response": sys.argv[1]}})
assert 'nh3' not in sys.modules and 'justhtml' not in sys.modules
"""
    subprocess.run([source_interpreter, "-I", "-B", "-c", script, REPORT_RESPONSE], check=True)


def test_report_renders_markdown_to_html_when_author_leaves_html_empty():
    source = {"id": "A", "reference": "paper", "identity": "not supplied", "coverage": "abstract"}
    doc = report_document(sources=[source], limitations=["Abstract only"])
    expected = json.loads(doc["artifacts"]["response"])
    validated = evidence_report.validate_evidence_report_document(doc)
    for key in ("markdown", "sources", "limitations"):
        assert validated[key] == expected[key]
    assert validated["html"].startswith("<!doctype html>")
    assert "Results" in validated["html"]
    assert "Abstract only" in validated["html"]
    assert "paper" in validated["html"]


def test_report_renders_deterministic_offline_html_without_changing_the_author_response():
    from justhtml import JustHTML

    fragment = ("<h1>Results</h1><table><tr><th>Device</th><td>27</td></tr></table>"
                "<details><summary>Source A</summary><pre><code>&lt;script&gt; &amp; a &lt; b</code></pre></details>")
    doc = report_document(html=fragment)
    original = deepcopy(doc)
    render = evidence_report.validate_evidence_report_document
    html = render(doc)["html"]
    assert doc == original and render(doc)["html"] == html
    assert html.startswith("<!doctype html>") and html.endswith("</body></html>")
    page = JustHTML(html, sanitize=False)
    assert page.query("head > meta[charset=utf-8]")
    viewport, = page.query("head > meta[name=viewport]")
    assert viewport.attrs and viewport.attrs["content"] == "width=device-width, initial-scale=1"
    csp, = page.query("head > meta[http-equiv]")
    assert csp.attrs and csp.attrs["http-equiv"] == "Content-Security-Policy"
    style, = page.query("style")
    digest = base64.b64encode(sha256(style.to_text(strip=False).encode()).digest()).decode()
    assert csp.attrs["content"] == f"default-src 'none'; base-uri 'none'; form-action 'none'; style-src 'sha256-{digest}'"
    assert html.index("Content-Security-Policy") < html.index("<style>") < html.index("<body>")
    assert page.query("body > main table td")[0].to_text() == "27"
    assert page.query("details summary")[0].to_text() == "Source A"
    assert page.query("pre code")[0].to_text() == "<script> & a < b"
    assert not page.query("script, svg, a, link, [style], [src], [href]")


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
    '<p>before</p><script>run()</script><p>after</p>', '<img src=x onerror=alert(1)>',
    '<svg><animate attributeName="href" values="javascript:run()"/></svg>',
    '<svg><foreignObject><p onmouseover="run()">event</p></foreignObject></svg>',
    '<math><mtext><table><mglyph><style><!--</style><img title="--><img src=x onerror=run()>">',
    '<p style="background:url(data:image/png;base64,AA==)">text</p>',
    '<picture><source srcset="//example.org 1x"><img src="data:,x"></picture>',
    '<a href="https://example.org/paper">Source</a>', '<a href="#id">Source</a>',
    '<a href="&#106;avascript:run()">Link</a>', '<details open ontoggle="run()">text</details>',
    '<p>safe</p>\0<script>', '<p>ok</p></main></body></html>', '<p>ok</p><!-- hidden -->',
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
        evidence_report.validate_evidence_report_document(report_document(html="<p>Results</p>" + insert))


@pytest.mark.parametrize("remove", ["<html>", "</head>", "<body>", "</body>", "</html>", "charset", "viewport",
                                    "width=device-width", "Content-Security-Policy", "default-src 'none'"])
def test_report_rejects_incomplete_author_shell(remove):
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="html"):
        evidence_report.validate_evidence_report_document(report_document(html=(_OFFLINE_HEAD + _OFFLINE_END).replace(remove, "")))


@pytest.mark.parametrize("unsafe", ["*", "https://site", "//site", "'unsafe-eval'", "'unsafe-inline'", "http:", "data:"])
def test_report_denies_unsafe_script_sources(unsafe):
    html = _OFFLINE_HEAD.replace("style-src", f"script-src {unsafe}; style-src") + _OFFLINE_END
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="expected_passive_fragment"):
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
def test_report_rejects_author_csp(policy):
    head = _OFFLINE_HEAD.replace("default-src 'none'; style-src 'unsafe-inline'", policy)
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="expected_passive_fragment"):
        evidence_report.validate_evidence_report_document(report_document(html=head + _OFFLINE_END))


def test_report_rejects_disguised_csp_http_equiv():
    head = _OFFLINE_HEAD.replace("Content-Security-Policy", " content-security-policy")
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="expected_passive_fragment"):
        evidence_report.validate_evidence_report_document(report_document(html=head + _OFFLINE_END))


@pytest.mark.parametrize("insert", [
    "<svg><style>path{fill:red}</style></svg>",
    "<svg><foreignObject><style>p{color:red}</style></foreignObject></svg>",
    "<math><style>mi{color:red}</style></math>",
])
def test_report_forbids_style_elements_in_foreign_content(insert):
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="expected_passive_fragment"):
        evidence_report.validate_evidence_report_document(report_document(html="<p>Results</p>" + insert))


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
        evidence_report.validate_evidence_report_document(report_document(html="<p>Results</p>" + insert))


def test_report_rejects_author_shell_and_embedded_images_fonts_and_links():
    head = _OFFLINE_HEAD.replace("style-src 'unsafe-inline'", "style-src 'unsafe-inline'; img-src data:; font-src DATA:")
    head = head.replace("</style>", "svg path{fill:url(#icon)}</style>")
    body = """<style>p{content:"/* @import */";background:image-set("data:image/png;base64,AA==" 1x,url(#icon) 2x)}
    @font-face{src:url('data:font/woff2;base64,AA==')}</style>
    <img src="data:image/png;base64,AA==" srcset="data:image/png;base64,AA== 1x, data:image/jpeg;base64,AQ== 2x">
    <link rel="preload" as="image" imagesrcset="data:image/png;base64,AA== 1x, data:image/jpeg;base64,AQ== 2x">
    <svg><use href="#icon"></use><rect fill="url(#grad)"/></svg>
    <a href="https://example.com/pr/1">PR</a><a href="http://example.org">Site</a><a href="#findings">Findings</a>"""
    for markup in (head + body + _OFFLINE_END, _OFFLINE_HEAD + "<p>Results</p>" + _OFFLINE_END, *body.splitlines()):
        with pytest.raises(evidence_report.InvalidEvidenceReportError, match="expected_passive_fragment"):
            evidence_report.validate_evidence_report_document(report_document(html=markup))


@pytest.mark.parametrize("insert", [
    "<code>&#47;home&#47;user&#47;secret.py</code>",
    '<span title="&#47;home&#47;user&#47;secret.py">Details</span>',
    '<img title="&#47;home&#47;user&#47;secret.py"/>',
])
def test_report_checks_decoded_html_paths_for_public_audiences(insert):
    document = report_document(html=insert)
    validate = evidence_report.validate_evidence_report_document
    if insert.startswith("<code>"):
        assert "/home/user/secret.py" in validate(document, public_audience=False)["html"]
    else:
        with pytest.raises(evidence_report.InvalidEvidenceReportError, match="expected_passive_fragment"):
            validate(document, public_audience=False)
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="private_path_in_public_report") as caught:
        validate(document, public_audience=True)
    assert caught.value.field == "html"


@pytest.mark.parametrize("public", [False, True])
@pytest.mark.parametrize("insert", ["<code>{}</code>", '<img title="{}"/>', "g<strong>hp</strong>&#95;" + "a" * 20])
def test_report_rejects_decoded_html_secrets_for_every_audience(insert, public):
    html = insert.format("ghp&#95;" + "a" * 20)
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="leaked_secret"):
        evidence_report.validate_evidence_report_document(report_document(html=html), public_audience=public)


@pytest.mark.parametrize("fragment", ["&#47;<code>home/user/secret.py</code>", "<p>ok</p>&#47;home/user/secret.py"])
def test_report_checks_adjacent_decoded_chunks_through_eof(fragment):
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="private_path_in_public_report"):
        evidence_report.validate_evidence_report_document(report_document(html=fragment), public_audience=True)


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
            html=value if field == "html" else "safe",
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


@pytest.mark.parametrize("preset,goal,path,skill", [
    ("ergora-design-council", "Compare alternatives", "root/composition", "ergora-design-rfc-review"),
    ("evidence-report", "Summarize optimization runs", "root/author", "ergora-optimization-report"),
    ("engineering-review", "Review RFC", "root/architecture", "ergora-design-rfc-review"),
    ("engineering-review", "pretrain.py", "root/correctness-and-tests", "ergora-pretraining-reviewer"),
    ("engineering-review", "post_training/ppo.py", "root/correctness", "ergora-posttraining-reviewer"),
])
def test_contextual_skills_are_suggestions_only(preset, goal, path, skill):
    from ergora.autopilot.prompts import _project_skills

    leaves = [{"path": path}]
    context = {"review_packet": {"changed_paths": [goal]}} if goal.endswith(".py") else {"goal": goal}
    hint, = _project_skills.skill_hints(preset, context, leaves, {})
    assert hint["severity"] == "info" and f"--leaf-skill {path}={skill}" in hint["message"]
    assert not _project_skills.skill_hints(preset, context, leaves, {path: [skill]})
    assert not _project_skills.skill_hints(preset, context, [], {})
    assert not _project_skills.skill_hints("engineering-review", {"goal": "review docs"}, leaves, {})


def test_evidence_report_and_measurement_reviewer_skill_contracts():
    from pathlib import Path

    presets_root = Path(__file__).resolve().parents[1] / "src" / "ergora" / "data" / "presets"
    report_skill = (presets_root / "skills" / "ergora-evidence-report" / "SKILL.md").read_text(encoding="utf-8")
    response_section = report_skill.split("## Response", 1)[1]
    assert r"Escape backslashes inside JSON strings (`\\`, never bare `\*` or `\_`)." in response_section

    reviewer_skill = (
        presets_root
        / "agents"
        / "ergora-measurement-reviewer"
        / "skills"
        / "ergora-measurement-reviewer"
        / "SKILL.md"
    ).read_text(encoding="utf-8")
    assert "measurement_ref" in reviewer_skill and "advance_incumbent" in reviewer_skill and "discard_to_incumbent" in reviewer_skill

    assert not (presets_root / "agents" / "ergora-dev-reviewer").exists()
    corr_skill = (
        presets_root
        / "agents"
        / "ergora-correctness-test-reviewer"
        / "skills"
        / "ergora-correctness-test-reviewer"
        / "SKILL.md"
    ).read_text(encoding="utf-8")
    assert "monotonic epoch/version freshness" in corr_skill
    assert "check-vs-use key or tenant identity parity" in corr_skill
