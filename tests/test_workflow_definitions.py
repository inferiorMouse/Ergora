"""Composition contracts through the public package, library and preview interfaces."""

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest
from fixtures.workflow_support import (
    EXAMPLES,
    READ,
    analysis_agent,
    child,
    definition,
    grant,
    imported,
    leaf,
    readonly_proposal_manifest,
    ref,
    write_bundle,
)

import ergora.definitions.agents as agent_definitions
import ergora.definitions.skills as skill_assets
import ergora.definitions.workflows as workflows
import ergora.operations.backups as backups
from ergora.configuration import validation as contracts
from ergora.storage.assets import digest_tree
from ergora.storage.state import State


@pytest.fixture
def workflow_retrospective(tmp_path):
    from fixtures.workflow_support import make_evidence, text_evidence

    import ergora.configuration.projects as projects
    import ergora.evidence.handoff as handoff

    repo = tmp_path / 'repo'
    subprocess.run(['git', 'init', str(repo)], check=True, capture_output=True)
    state = State(tmp_path / 'state')
    projects.create(state, 'demo', repo)
    agent = agent_definitions.import_bundle(state, EXAMPLES / 'agents/architecture-reviewer')
    inner = workflows.import_bundle(state, write_bundle(tmp_path / 'inner',
        definition('inner-review', [leaf('review', ref(agent, 'agent'))]), 'Complete child context.\r\n' * 100))
    nodes = [child('first', ref(inner, 'workflow')), child('second', ref(inner, 'workflow')),
             {'id': 'gather', 'join': 'all', 'depends_on': ['first', 'second']}]
    source = write_bundle(tmp_path / 'target', definition('target-workflow', nodes), '完整保留限定。\r\n' * 300)
    skill = source / 'skills/target-guide'
    skill.mkdir(parents=True)
    (skill / 'SKILL.md').write_bytes(b'---\nname: target-guide\ndescription: Preserve original qualifications\n---\nKeep unknowns visible.\n')
    (skill / 'references/empty').mkdir(parents=True)
    document = json.loads((source / 'workflow.json').read_bytes())
    document['resources'].append({'id': 'target-guide', 'kind': 'skill', 'path': 'skills/target-guide', 'digest': digest_tree(skill)[0]})
    (source / 'workflow.json').write_bytes(json.dumps(document).encode())
    target = workflows.import_bundle(state, source)
    target_manifest = workflows.prepare_manifest(state.root, document['id'], document['version'], grant(), tmp_path / 'target-manifest')
    author = readonly_proposal_manifest(state, tmp_path / 'author-manifest')
    index, blobs = text_evidence(make_evidence(), ['Original failure; cost unrecorded.\r\n'])
    packet = tmp_path / 'evidence.zip'
    collected = handoff.create(index, lambda artifact: blobs[artifact['sha256']], packet)
    return state, packet, target, {
        'packet_sha256': collected['sha256'], 'target_manifest': Path(target_manifest['path']),
        'target_digest': target_manifest['digest'], 'next_version': '1.0.1',
        'objective': 'Propose a source-supported root revision, preserving all existing gates.',
        'manifest': author, 'instance': 'root/propose', 'destination': tmp_path / 'input',
        'max_prompt_bytes': 500000}


def workflow_proposal(input_path, result_path):
    import base64

    task = json.loads((input_path / 'task.txt').read_bytes())
    artifact = task['evidence']['artifacts'][0]
    document = deepcopy(task['baseline']['definition'])
    document['version'] = task['baseline']['next_version']
    document['description'] += '; retain uncertainty in source observations'
    document['nodes'][1]['depends_on'].append(document['nodes'][0]['id'])
    text = ('完整保留限定与失败；成本未知。\r\n' * 300).encode()
    proposal = {'schema_version': 1, 'evidence_sha256': task['evidence']['sha256'], 'baseline_digest': task['baseline']['digest'],
        'observations': [{'claim': 'The source records a failure.', 'uncertainty': 'No measured quality or performance benefit.',
            'citations': [{'job_id': artifact['job_id'], 'name': artifact['artifact']['name'], 'sha256': artifact['artifact']['sha256']}]}],
        'negative_results': ['Original failure retained.'], 'cost_and_uncertainty': 'Costs unrecorded; serialization may increase latency.',
        'candidate': {'definition': document, 'resource_changes': {'schema_version': 1, 'operations': [
            {'op': 'write', 'path': 'instructions.md', 'content_base64': base64.b64encode(text).decode(), 'executable_bits': 0}]},
            'hypothesis': 'Explicit ordering and qualifications may improve interpretation.', 'applicability': 'This frozen workflow only.',
            'evaluation_plan': 'Compare a fixed trusted workload and independent holdout; measure regressions and costs.'}}
    result_path.write_bytes(json.dumps({'summary': 'Bounded workflow proposal.', 'artifacts': {'response': json.dumps(proposal)}}).encode())
    return proposal, text


def test_workflow_retrospective_complete_offline_revision_export_import_and_old_manifest(workflow_retrospective, tmp_path, capsys):
    import ergora.improvement.retrospectives as retrospectives
    import ergora.interfaces.cli as cli

    state, packet, target, options = workflow_retrospective
    original = workflows.inspect_manifest(options['target_manifest'], material=True)
    prepared = retrospectives.prepare_workflow(state, 'demo', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
    task = json.loads((options['destination'] / 'task.txt').read_bytes())
    for name, file in task['baseline']['files'].items():
        assert file['text'].encode() == (options['target_manifest'] / name).read_bytes()
    assert any(name.endswith('/skills/target-guide/references/empty') for name in task['baseline']['directories'])
    result = tmp_path / 'result.json'
    proposal, text = workflow_proposal(options['destination'], result)
    sha = hashlib.sha256(result.read_bytes()).hexdigest()
    shutil.rmtree(options['target_manifest'])
    shutil.rmtree(tmp_path / 'target')
    packet.unlink()
    readback = retrospectives.inspect_input(options['destination'], project_id='demo')
    assert readback['digest'] == prepared['digest'] and readback['retrospective_request'] == task
    unused = tmp_path / 'unused-state'
    assert cli.main(['--home', str(unused), 'workflow', 'plumbing', 'retrospective', 'check-workflow', str(options['destination']), str(result),
                     '--result-sha256', sha]) == 0
    checked = json.loads(capsys.readouterr().out)
    assert not unused.exists() and checked['input_digest'] == prepared['digest']
    assert retrospectives.check_workflow(options['destination'], result, project_id='demo', input_digest=prepared['digest']) == checked
    destination = tmp_path / 'candidate'
    receipt = retrospectives.export_workflow(options['destination'], result, destination, result_sha256=sha,
                                              candidate_digest=checked['candidate_digest'], project_id='demo', input_digest=prepared['digest'])
    assert (destination / 'instructions.md').read_bytes() == text
    assert (destination / 'skills/target-guide/references/empty').is_dir()
    assert checked['revision_preview']['directory_changes']['removed'] == []
    assert workflows.inspect_bundle(destination)['digest'] == receipt['candidate_digest']
    assert workflows.get(state, target['definition']['id'], target['definition']['version'])['digest'] == target['digest']
    imported = workflows.import_bundle(state, destination)
    assert imported['digest'] == checked['candidate_digest']
    new = workflows.prepare_manifest(state.root, target['definition']['id'], options['next_version'], grant(), tmp_path / 'new-manifest')
    new_graph = workflows.inspect_manifest(Path(new['path']), material=True)['composition']
    assert 'root/first' in next(item for item in new_graph['instances'] if item['path'] == 'root/second')['depends_on']
    assert original['composition']['root']['digest'] == target['digest']
    assert workflows.preview(state.root, target['definition']['id'], target['definition']['version'], grant()) == original['composition']
    assert workflows.inspect_input(options['destination'])['digest'] == prepared['digest']
    assert retrospectives.check_workflow(options['destination'], result) == checked
    assert not checked['quality_evaluated'] and not receipt['adoption_authorized']
    assert not list(tmp_path.glob('.retrospective-workflow-export-*'))


@pytest.mark.parametrize('change,reason', [
    ('authority', 'authority'), ('version', 'version'), ('child', 'every node'), ('dependency', 'dependency'),
    ('resource', 'root resource declarations'), ('outside', 'declared root resources'),
    ('cycle', 'cycle'), ('source', 'frozen source'), ('citation', 'absent'),
])
def test_workflow_retrospective_rejects_authority_or_gate_changes(workflow_retrospective, tmp_path, capsys, change, reason):
    import ergora.improvement.retrospectives as retrospectives
    import ergora.interfaces.cli as cli

    state, packet, target, options = workflow_retrospective
    retrospectives.prepare_workflow(state, 'demo', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
    result = tmp_path / 'result.json'
    proposal, _ = workflow_proposal(options['destination'], result)
    candidate = proposal['candidate']
    document = candidate['definition']
    if change == 'authority':
        document['permissions']['shell'] = True
    elif change == 'version':
        document['version'] = '2.0.0'
    elif change == 'child':
        document['nodes'][0]['ref']['digest'] = '0' * 64
    elif change == 'dependency':
        document['nodes'][-1]['depends_on'].remove('first')
    elif change == 'resource':
        document['resources'][0]['id'] = 'new-resource'
    elif change == 'outside':
        candidate['resource_changes']['operations'][0]['path'] = 'undeclared.txt'
    elif change == 'cycle':
        document['nodes'][0]['depends_on'].append('second')
    elif change == 'source':
        proposal['baseline_digest'] = '0' * 64
    elif change == 'citation':
        proposal['observations'][0]['citations'][0]['sha256'] = '0' * 64
    result.write_bytes(json.dumps({'summary': 'Unsafe proposal.', 'artifacts': {'response': json.dumps(proposal)}}).encode())
    unused = tmp_path / 'unused-state'
    assert cli.main(['--home', str(unused), 'workflow', 'plumbing', 'retrospective', 'check-workflow', str(options['destination']), str(result)]) == 2
    captured = capsys.readouterr()
    assert not captured.out and reason.casefold() in captured.err.casefold() and not unused.exists()
    assert workflows.get(state, target['definition']['id'], target['definition']['version'])['digest'] == target['digest']


def test_workflow_retrospective_null_explicit_selection_and_no_replace(workflow_retrospective, tmp_path):
    import ergora.improvement.retrospectives as retrospectives

    state, packet, target, options = workflow_retrospective
    with pytest.raises(ValueError, match='manifest digest'):
        retrospectives.prepare_workflow(state, 'demo', packet, [{'job_id': 'job-1', 'name': 'record'}],
                                         **{**options, 'target_digest': '0' * 64})
    assert not options['destination'].exists()
    retrospectives.prepare_workflow(state, 'demo', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
    result = tmp_path / 'result.json'
    workflow_proposal(options['destination'], result)
    checked = retrospectives.check_workflow(options['destination'], result)
    for sha, digest, destination, reason in [
        ('0' * 64, checked['candidate_digest'], tmp_path / 'absent', 'original bytes'),
        (checked['result_sha256'], '0' * 64, tmp_path / 'absent', 'selected digest'),
        (checked['result_sha256'], checked['candidate_digest'], options['destination'] / 'inside', 'frozen input'),
        (checked['result_sha256'], checked['candidate_digest'], options['target_manifest'], 'new retrospective export'),
    ]:
        with pytest.raises(ValueError, match=reason):
            retrospectives.export_workflow(options['destination'], result, destination, result_sha256=sha, candidate_digest=digest)
    assert not (tmp_path / 'absent').exists()
    outer = json.loads(result.read_bytes())
    proposal = json.loads(outer['artifacts']['response'])
    proposal['candidate'] = None
    outer['artifacts']['response'] = json.dumps(proposal)
    result.write_bytes(json.dumps(outer).encode())
    checked = retrospectives.check_workflow(options['destination'], result)
    assert checked['candidate_digest'] is None
    with pytest.raises(ValueError, match='no workflow candidate'):
        retrospectives.export_workflow(options['destination'], result, tmp_path / 'absent',
                                        result_sha256=checked['result_sha256'], candidate_digest='0' * 64)


def test_workflow_retrospective_preserves_the_frozen_grant_and_complete_root_view(workflow_retrospective, tmp_path):
    import ergora.improvement.retrospectives as retrospectives

    state, packet, target, options = workflow_retrospective
    original = workflows.inspect_manifest(options['target_manifest'], material=True)
    strict = workflows.prepare_manifest(state.root, target['definition']['id'], target['definition']['version'],
        grant(material_bytes=original['composition']['usage']['material_bytes']), tmp_path / 'strict-manifest')
    options.update(target_manifest=Path(strict['path']), target_digest=strict['digest'])
    retrospectives.prepare_workflow(state, 'demo', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
    result = tmp_path / 'result.json'
    workflow_proposal(options['destination'], result)
    with pytest.raises(ValueError, match='material_bytes budget'):
        retrospectives.check_workflow(options['destination'], result)
    outer = json.loads(result.read_bytes())
    proposal = json.loads(outer['artifacts']['response'])
    proposal['candidate'] = None
    outer['artifacts']['response'] = json.dumps(proposal)
    result.write_bytes(json.dumps(outer).encode())
    assert retrospectives.check_workflow(options['destination'], result)['candidate_digest'] is None
    task = json.loads((options['destination'] / 'task.txt').read_bytes())
    task['baseline']['definition']['description'] = 'A view that differs from the complete frozen manifest.'
    changed = workflows.prepare_input_from_manifest(options['manifest'], options['instance'], json.dumps(task).encode(),
                                                     tmp_path / 'changed-input', options['max_prompt_bytes'])
    with pytest.raises(ValueError, match='Frozen retrospective root'):
        retrospectives.check_workflow(Path(changed['path']), result)


@pytest.mark.parametrize('place', ['baseline', 'candidate'])
@pytest.mark.parametrize('content', [b'ordinary\x00binary', b'\xff\x01binary'])
def test_workflow_retrospective_rejects_binary_skill_support_files_at_its_own_boundary(workflow_retrospective, tmp_path, place, content):
    import base64

    import ergora.improvement.retrospectives as retrospectives

    state, packet, target, options = workflow_retrospective
    before = workflows.definitions(state)
    changes = {'schema_version': 1, 'operations': [{'op': 'write', 'path': 'skills/target-guide/references/data.bin',
        'content_base64': base64.b64encode(content).decode(), 'executable_bits': 0}]}
    if place == 'baseline':
        # The general-purpose library continues to support ordinary binary attachments.
        document = deepcopy(target['definition'])
        document['version'] = '1.0.2'
        preview = workflows.revise(state, document['id'], target['definition']['version'], target['digest'], document,
            resource_changes=changes, preview_resources=True)
        workflows.revise(state, document['id'], target['definition']['version'], target['digest'], preview['definition'],
            resource_changes=changes, accepted_candidate=preview['candidate'], publish=True)
        target_manifest = workflows.prepare_manifest(state.root, document['id'], document['version'], grant(), tmp_path / 'binary-manifest')
        options.update(target_manifest=Path(target_manifest['path']), target_digest=target_manifest['digest'], next_version='1.0.3')
        with pytest.raises(ValueError):
            retrospectives.prepare_workflow(state, 'demo', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
        assert not options['destination'].exists()
    else:
        retrospectives.prepare_workflow(state, 'demo', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
        result = tmp_path / 'binary-result.json'
        proposal, _ = workflow_proposal(options['destination'], result)
        proposal['candidate']['resource_changes'] = changes
        result.write_bytes(json.dumps({'summary': 'Binary proposal.', 'artifacts': {'response': json.dumps(proposal)}}).encode())
        with pytest.raises(ValueError):
            retrospectives.check_workflow(options['destination'], result)
        assert workflows.definitions(state) == before




@pytest.mark.skipif(os.name != "posix", reason="requires POSIX permission modes and umask")
@pytest.mark.parametrize("kind", ["agent", "workflow"])
@pytest.mark.parametrize("mode", [0o600, 0o664])
def test_import_and_revision_publish_a_private_index(tmp_path, kind, mode):
    previous_umask = os.umask(0o002)
    try:
        state = State(tmp_path / "state")
        agent = agent_definitions.import_bundle(state, EXAMPLES / "agents/architecture-reviewer")
        owner = agent_definitions if kind == "agent" else workflows
        original = agent if kind == "agent" else workflows.import_bundle(state, write_bundle(
            tmp_path / "workflow", definition("mode-preservation", [leaf("review", ref(agent, "agent"))])))
        index = state.root / f"{kind}-definitions/index.json"
        assert index.stat().st_mode & 0o7777 == 0o600
        before = json.loads(index.read_bytes())
        index.chmod(mode)
        updated = {**original["definition"], "version": "1.0.1"}
        published = owner.revise(state, updated["id"], original["definition"]["version"],
                                 original["digest"], updated, publish=True)
        assert index.stat().st_mode & 0o7777 == 0o600
        after = json.loads(index.read_bytes())
        expected = deepcopy(before)
        expected["definitions"][updated["id"]][updated["version"]] = published["digest"]
        assert after == expected
        assert owner.get(state, updated["id"], original["definition"]["version"]) == original
        assert owner.get(state, updated["id"], updated["version"])["digest"] == published["digest"]
    finally:
        os.umask(previous_umask)


def test_examples_expand_serial_and_parallel_all_join_without_dependency_inheritance(tmp_path):
    for schema in contracts.WORKFLOW_DEFINITIONS.values():
        contracts.StrictValidator.check_schema(schema)
    contracts.StrictValidator.check_schema(contracts.COMPOSITION_GRANT)
    state = State(tmp_path / "state")
    for source in sorted((EXAMPLES / "agents").iterdir()):
        agent_definitions.import_bundle(state, source)
    for source in sorted((EXAMPLES / "composition/agents").iterdir()):
        agent_definitions.import_bundle(state, source)
    for name in ("structure-review", "correctness-review", "test-value-review", "parallel-review", "kernel-delivery", "review-requirements"):
        workflows.import_bundle(state, EXAMPLES / "composition" / name)
    permissions = json.loads((EXAMPLES / "composition/preview-grant.json").read_text())
    result = workflows.preview(state.root, "kernel-delivery", "1.0.0", permissions)
    assert result["executable"] is False and result["usage"]["instances"] == 10
    items = {item["path"]: item for item in result["instances"]}
    assert items["root"]["levels"] == [["root/implement"], ["root/review"]]
    assert len(items["root/review"]["levels"][0]) == 3
    assert set(items["root/review/gather"]["depends_on"]) == {
        "root/review/structure", "root/review/correctness", "root/review/test-value"}
    assert items["root/review"]["depends_on"] == ["root/implement"]
    assert len({item["path"] for item in result["instances"]}) == 10
    for item in items.values():
        if item["kind"] == "agent" and item["role"] == "reviewer":
            ids = [identity for resource in item["resources"] for identity in resource["ids"]]
            assert "kernel-measurement" not in ids and "kernel-delivery-instructions" in ids
            assert "parallel-review-instructions" in ids
            for resource in item["resources"]:
                assert resource["text"] in item["prompt"]
    assert workflows.preview(state.root, "kernel-delivery", "1.0.0", permissions) == result
    new = workflows.preview(state.root, "review-requirements", "1.0.0", permissions)
    assert new["schema_version"] == 1
    assert {item["path"]: item["review_requirement"] for item in new["instances"] if item["kind"] == "agent"} == {
        "root/structure": "required", "root/test-value": "advisory"}


@pytest.mark.parametrize("contract", ["engineering-review-v1", "evidence-report-v1"])
def test_response_contract_requires_direct_agents_in_root_and_nested_workflows(base, contract):
    state, agent, _ = base
    inner = imported(base, definition("inner", [leaf("plain", agent)]))
    middle = imported(base, definition("middle", [child("child", ref(inner, "workflow"))]))
    outer = imported(base, {**definition("outer", [child("middle", ref(middle, "workflow")), leaf("direct", agent)]),
                            "response_contract": contract})
    graph = workflows.preview(state.root, "outer", "1.0.0", grant())
    assert {item["path"]: item.get("response_contract") for item in graph["instances"] if item["kind"] == "agent"} == {
        "root/direct": contract, "root/middle/child/plain": None,
    }
    revision = {**middle["definition"], "version": "1.0.1", "response_contract": contract}
    with pytest.raises(ValueError, match="response_contract requires a direct Agent at root"):
        workflows.revise(state, "middle", "1.0.0", middle["digest"], revision)
    result = workflows.revision_impact(state.root, "middle", "1.0.0", middle["digest"], revision,
        selection={"schema_version": 1, "roots": [{"ref": ref(outer, "workflow"), "grant": grant()}]})["impact"]
    assert result["candidate"]["standalone"]["blocker"]["path"] == "root"
    assert result["roots"][0]["projection"]["blocker"]["path"] == "root/middle"


@pytest.mark.parametrize("publish", [False, True])
def test_revision_uses_complete_current_compilation_before_publication(base, publish):
    state, agent, _ = base
    original = imported(base, definition("bounded-root", [leaf("review", agent)]))
    revised = deepcopy(original["definition"])
    revised.update(version="1.0.1", permissions={**READ, "read": ["definitions"]})
    index = state.root / "workflow-definitions/index.json"
    before = index.read_bytes()
    with pytest.raises(ValueError, match="Permission exceeds ancestor/project"):
        workflows.revise(state, revised["id"], original["definition"]["version"], original["digest"], revised,
                         publish=publish)
    assert index.read_bytes() == before
    assert workflows.get(state, revised["id"], original["definition"]["version"]) == original


def test_revision_impact_uses_exact_roots_and_keeps_existing_revision_identity(base, capsys, monkeypatch):
    from ergora.interfaces import cli
    from ergora.storage.assets import inventory_tree

    state, agent, folder = base
    original = imported(base, definition("shared-work", [leaf("review", agent)]), "Original instructions.\n")
    middle = imported(base, definition("middle", [child("work", ref(original, "workflow"))]))
    outer = imported(base, definition("outer", [child("first", ref(middle, "workflow")),
                                               child("second", ref(middle, "workflow"))]))
    outer_ref = ref(outer, "workflow")
    before = workflows.preview(state.root, "outer", "1.0.0", grant())
    saved = workflows.prepare_manifest(state.root, "outer", "1.0.0", grant(), folder / "original-manifest")
    revision = {**original["definition"], "version": "1.0.1"}
    changes = {"schema_version": 1, "operations": [
        {"op": "write", "path": "instructions.md",
         "content_base64": base64.b64encode("更完整的说明。\n".encode()).decode(), "executable_bits": 0},
    ]}
    snapshot = inventory_tree(state.root)
    options = {"resource_changes": changes, "preview_resources": True}
    normal = workflows.revise(state, "shared-work", "1.0.0", original["digest"], revision, **options)
    checked = workflows.revise(state, "shared-work", "1.0.0", original["digest"], revision, **options,
                               impact={"schema_version": 1, "roots": [{"ref": outer_ref, "grant": grant()}]})
    assert {key: value for key, value in checked.items() if key != "impact"} == normal
    report = checked["impact"]
    assert report["status"] == "checked" and not report["executable"] and not checked["published"]
    row = report["roots"][0]
    assert row["affected_paths"] == ["root/first/work", "root/second/work"]
    assert row["affected_leaves"] == ["root/first/work/review", "root/second/work/review"]
    assert row["baseline"]["scopes"][0]["material_bytes"] == before["usage"]["material_bytes"]
    for phase in (row["baseline"], row["projection"]):
        assert phase["scopes"][0]["material_bytes"] == sum(item["material_bytes"] for item in phase["leaves"])
        for item in phase["leaves"]:
            assert item["material_bytes"] == sum(resource["rendered_bytes"] for resource in item["resources"])
    updates = report["required_parent_revisions"]
    assert [plan["ref"] for plan in updates] == [ref(middle, "workflow"), outer_ref]
    assert [site["path"] for site in updates[0]["references"]] == row["affected_paths"]
    assert all(site["replacement"] == report["candidate"]["ref"] for site in updates[0]["references"])
    assert all(site["replacement"] is None for site in updates[1]["references"])

    blocked = workflows.revision_impact(state.root, "shared-work", "1.0.0", original["digest"],
        {**revision, "limits": {**revision["limits"], "material_bytes": 1}},
        selection={"schema_version": 1, "roots": [{"ref": outer_ref, "grant": grant()}]}, **options)
    failure = blocked["impact"]["candidate"]["standalone"]
    assert failure["status"] == "blocked" and failure["blocker"]["path"] == "root/review"
    assert "candidate" not in blocked

    old_child = child("original", ref(original, "workflow"))
    wrapper = {**revision, "resources": [], "nodes": [old_child],
               "outputs": {"result": {"node": "original", "output": "result"}}}
    wrapped = workflows.revision_impact(state.root, "shared-work", "1.0.0", original["digest"], wrapper,
        selection={"schema_version": 1, "roots": [{"ref": outer_ref, "grant": grant()}]})
    assert wrapped["impact"]["status"] == "checked"
    assert [item["path"] for item in wrapped["impact"]["roots"][0]["projection"]["leaves"]] == [
        "root/first/work/original/review", "root/second/work/original/review",
    ]

    document = folder / "revision.json"
    document.write_text(json.dumps(revision))
    selection = folder / "selection.json"
    selection.write_text(json.dumps({"schema_version": 1, "roots": [
        {"ref": outer_ref, "grant": grant()},
        {"ref": {**outer_ref, "digest": "0" * 64}, "grant": grant()},
        {"ref": ref(original, "workflow"), "grant": grant()},
    ]}))

    def deny_state(*args, **kwargs):
        pytest.fail("read-only revision impact constructed State")

    monkeypatch.setattr(cli, "State", deny_state)
    arguments = ["--home", str(state.root), "workflow", "plumbing", "revise", "shared-work", "1.0.0",
                 "--base-digest", original["digest"], "--document", str(document), "--impact", str(selection)]
    assert cli.main(arguments) == 2
    assert "requires --check or --preview-resources" in capsys.readouterr().err
    assert cli.main([*arguments, "--check"]) == 1
    observed = json.loads(capsys.readouterr().out)["impact"]
    assert observed["status"] == "unverified"
    assert [row["status"] for row in observed["roots"]] == ["checked", "unverified", "checked"]
    missing = observed["roots"][1]
    assert missing["baseline"]["blocker"]["reference"]["digest"] == "0" * 64
    assert missing["projection"] is None
    assert inventory_tree(state.root) == snapshot
    assert workflows.inspect_manifest(Path(saved["path"]), material=True)["composition"] == before


def test_revision_plan_prepares_shared_parents_from_published_replacements(base, capsys, monkeypatch):
    from ergora.interfaces import cli
    from ergora.storage.assets import inventory_tree

    state, agent, folder = base
    old, published = [], []
    for identity in ("shared-input", "shared-check"):
        doc = definition(identity, [leaf("review", agent)])
        old.append(ref(imported(base, doc, "Original material.\n"), "workflow"))
        newer = {**doc, "version": "1.0.1"}
        published.append(ref(imported(base, newer, "Revised material.\n"), "workflow"))
    middle = ref(imported(base, definition("shared-parent", [child("first", old[0]), child("second", old[0]),
                                                            child("check", old[1])])), "workflow")
    roots = [ref(imported(base, definition(identity, [child("parent", middle)]), "Preserve this root.\n"), "workflow")
             for identity in ("left-root", "right-root")]
    original = workflows.preview(state.root, "left-root", "1.0.0", grant())
    saved = workflows.prepare_manifest(state.root, "left-root", "1.0.0", grant(), folder / "original-revision-plan-manifest")
    reserved = {**workflows.get(state, "right-root", "1.0.0")["definition"], "version": "1.0.2"}
    workflows.revise(state, "right-root", "1.0.0", roots[1]["digest"], reserved, publish=True)
    selection = {"schema_version": 1, "roots": [{"ref": root, "grant": grant()} for root in roots],
                 "replacements": [{"base": child_ref, "published": replacement}
                                  for child_ref, replacement in zip(old, published, strict=True)],
                 "versions": [{"base": parent, "version": "1.0.1"} for parent in (middle, *roots)]}
    original_store = inventory_tree(state.root)

    with pytest.raises(ValueError, match="Specify a different next version for parent right-root"):
        workflows.plan_revisions(state.root, {**selection, "versions": selection["versions"][:-1]})
    stale = deepcopy(selection)
    stale["replacements"][0]["published"]["digest"] = "0" * 64
    with pytest.raises(ValueError, match="reference digest mismatch"):
        workflows.plan_revisions(state.root, stale)
    collision = deepcopy(selection)
    collision["versions"][-1]["version"] = "1.0.2"
    with pytest.raises(ValueError, match="right-root@1.0.2 already exists with different content"):
        workflows.plan_revisions(state.root, collision)
    over_limit = deepcopy(selection)
    over_limit["roots"][1]["grant"]["limits"]["material_bytes"] = 1
    with pytest.raises(ValueError, match="material_bytes budget exceeded"):
        workflows.plan_revisions(state.root, over_limit)

    def deny_state(*args, **kwargs):
        pytest.fail("A revision plan initialized the control store")

    monkeypatch.setattr(cli, "State", deny_state)
    request = folder / "revision-plan.json"
    request.write_text(json.dumps(selection), encoding="utf-8")
    assert cli.main(["--home", str(state.root), "workflow", "plumbing", "plan-revisions", str(request)]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert not plan["published"] and not plan["executable"]
    assert [row["base"] for row in plan["parents"]] == [middle, *roots]
    shared, left, right = plan["parents"]
    assert shared["changed_nodes"] == ["first", "second", "check"]
    assert [node["ref"] for node in shared["definition"]["nodes"]] == [published[0], *published]
    assert all(row["definition"]["nodes"][0]["ref"] == shared["candidate"] for row in (left, right))
    assert inventory_tree(state.root) == original_store

    object_path = state.root / "workflow-definitions/objects" / shared["candidate"]["digest"]
    old_middle = workflows.get(state, middle["id"], middle["version"])
    shutil.copytree(old_middle["path"], object_path)
    try:
        with pytest.raises(ValueError, match="Stored Workflow definition identity changed"):
            workflows.plan_revisions(state.root, selection)
    finally:
        shutil.rmtree(object_path)

    for draft in plan["parents"]:
        parent = draft["base"]
        result = workflows.revise(state, parent["id"], parent["version"], parent["digest"], draft["definition"], publish=True)
        assert ref(result, "workflow") == draft["candidate"]
        before = workflows.get(state, parent["id"], parent["version"])["files"]
        assert {name: value for name, value in result["files"].items() if name != "workflow.json"} == {
            name: value for name, value in before.items() if name != "workflow.json"}
    for row in plan["roots"]:
        ref_value = row["candidate"]
        assert workflows.preview(state.root, ref_value["id"], ref_value["version"], row["grant"])["preview_sha256"] == row["preview_sha256"]
    assert workflows.plan_revisions(state.root, selection) == plan
    assert workflows.inspect_manifest(Path(saved["path"]), material=True)["composition"] == original
    retained = folder / "retained-parent-object"
    object_path.rename(retained)
    try:
        with pytest.raises(ValueError, match="Stored Workflow definition is missing"):
            workflows.plan_revisions(state.root, selection)
    finally:
        retained.rename(object_path)


def test_revision_impact_checks_shrink_to_fit_after_baseline_capacity_stop(base):
    state, agent, _ = base
    shared = imported(base, definition("shared-review", [leaf("review", agent)]), "Complete original notes.\n" * 500)
    reference = ref(shared, "workflow")
    root = imported(base, definition("selected-root", [
        child("first", reference), leaf("last", agent), child("later", reference),
    ]))
    wide = workflows.preview(state.root, "selected-root", "1.0.0", grant())
    leaves = {item["path"]: item["material_bytes"] for item in wide["instances"] if item["kind"] == "agent"}
    selected_grant = grant(material_bytes=leaves["root/first/review"] + leaves["root/last"] - 1)
    document = {**shared["definition"], "version": "1.0.1"}
    operations = {"schema_version": 1, "operations": [
        {"op": "write", "path": "instructions.md",
         "content_base64": base64.b64encode(b"Small revision.\n").decode(), "executable_bits": 0},
    ]}
    result = workflows.revision_impact(state.root, "shared-review", "1.0.0", shared["digest"], document,
        selection={"schema_version": 1, "roots": [{"ref": ref(root, "workflow"), "grant": selected_grant}]},
        resource_changes=operations, preview_resources=True)
    checked = result["impact"]
    assert checked["status"] == "checked"
    row = checked["roots"][0]
    assert row["baseline"]["blocker"]["path"] == "root/last"
    assert row["baseline"]["scopes"][0]["material_bytes"] == selected_grant["limits"]["material_bytes"] + 1
    assert not row["baseline"]["scopes"][0]["complete"] and not row["comparison_complete"]
    assert all(scope["path"] != "root/later" for scope in row["baseline"]["scopes"])
    assert row["projection"]["scopes"][0]["complete"] and row["projection"]["scopes"][0]["remaining_bytes"] > 0
    assert row["affected_paths"] == ["root/first", "root/later"]
    assert [site["path"] for site in checked["required_parent_revisions"][0]["references"]] == row["affected_paths"]
    assert {item["path"]: item["baseline"] for item in row["leaf_coverage"]} == {
        "root/first/review": "measured", "root/later/review": "unverified",
    }
    committed = workflows.revise(state, "shared-review", "1.0.0", shared["digest"], result["definition"],
        resource_changes=operations, accepted_candidate=result["candidate"], publish=True)
    root_document = deepcopy(root["definition"])
    root_document["version"] = "1.0.1"
    for node in root_document["nodes"]:
        if node["ref"] == reference:
            node["ref"] = ref(committed, "workflow")
    workflows.revise(state, "selected-root", "1.0.0", root["digest"], root_document, publish=True)
    actual = workflows.preview(state.root, "selected-root", "1.0.1", selected_grant)
    assert actual["usage"]["material_bytes"] == row["projection"]["scopes"][0]["material_bytes"]


def test_revision_impact_distinguishes_unreached_and_removed_leaves(base):
    state, agent, _ = base
    shared = imported(base, definition("shared-review", [leaf("a", agent), leaf("removed", agent)]),
                      "Original shared notes.\n")
    root = imported(base, definition("selected-root", [child("shared", ref(shared, "workflow"))]))
    wide = workflows.preview(state.root, "selected-root", "1.0.0", grant())
    selected_grant = grant(material_bytes=wide["usage"]["material_bytes"] + 500)
    revised = definition("shared-review", [leaf("a", agent), leaf("later", agent)])
    revised.update(version="1.0.1", resources=shared["definition"]["resources"])
    selection = {"schema_version": 1, "roots": [{"ref": ref(root, "workflow"), "grant": selected_grant}]}
    changes = {"schema_version": 1, "operations": [
        {"op": "write", "path": "instructions.md",
         "content_base64": base64.b64encode(b"Expanded notes.\n" * 700).decode(), "executable_bits": 0},
    ]}
    blocked = workflows.revision_impact(state.root, "shared-review", "1.0.0", shared["digest"], revised,
        selection=selection, resource_changes=changes, preview_resources=True)["impact"]["roots"][0]
    assert blocked["projection"]["blocker"]["path"] == "root/shared/a"
    assert not blocked["comparison_complete"]
    coverage = {item["path"]: (item["baseline"], item["projection"]) for item in blocked["leaf_coverage"]}
    assert coverage == {
        "root/shared/a": ("measured", "attempted"),
        "root/shared/later": ("absent", "unreached"),
        "root/shared/removed": ("measured", "unverified"),
    }
    passed = workflows.revision_impact(state.root, "shared-review", "1.0.0", shared["digest"], revised,
        selection=selection)["impact"]["roots"][0]
    assert passed["projection"]["status"] == "checked" and passed["comparison_complete"]
    assert next(item for item in passed["leaf_coverage"] if item["path"] == "root/shared/removed")["projection"] == "absent"


def test_review_requirement_belongs_to_each_versioned_instance_and_survives_nested_freezing(base):
    state, agent, directory = base
    original = imported(base, definition("expert-review", [leaf("review", agent)]))
    before = workflows.preview(state.root, "expert-review", "1.0.0", grant())
    doc = definition("expert-review", [
        {**leaf("required", agent), "review_requirement": "required"},
        {**leaf("advice", agent), "review_requirement": "advisory"},
        {"id": "gather", "join": "all", "depends_on": ["required", "advice"]}])
    doc["version"] = "2.0.0"
    updated = imported(base, doc)
    outer = definition("nested-requirements", [child("one", ref(updated, "workflow")),
                                                child("two", ref(updated, "workflow"))])
    imported(base, outer)
    preview = workflows.preview(state.root, "nested-requirements", "1.0.0", grant())
    assert preview["schema_version"] == 1
    members = {item["path"]: item for item in preview["instances"] if item["kind"] == "agent"}
    assert {path: item["review_requirement"] for path, item in members.items()} == {
        "root/one/advice": "advisory", "root/one/required": "required",
        "root/two/advice": "advisory", "root/two/required": "required"}
    assert all(item["ref"] == agent and item["permissions"] == READ for item in members.values())
    assert workflows.preview(state.root, "expert-review", "1.0.0", grant()) == before
    assert before["schema_version"] == 1 and "review_requirement" not in before["instances"][-1]
    assert workflows.get(state, "expert-review", "1.0.0")["digest"] == original["digest"]
    manifest = workflows.prepare_manifest(state.root, "nested-requirements", "1.0.0", grant(), directory / "manifest")
    exported = workflows.export(state, "expert-review", "2.0.0", directory / "export-pkg")
    assert exported["digest"] == updated["digest"]
    assert workflows.inspect_bundle(Path(exported["destination"]))["definition"] == doc
    archive = directory / "requirements-backup"
    assert backups.create(state.root, archive, offline=True)["workflow_definitions"] == 3
    shutil.rmtree(state.root)
    assert workflows.inspect_manifest(Path(manifest["path"]), material=True)["composition"] == preview
    backups.restore(state.root, archive, offline=True)
    assert workflows.preview(state.root, "nested-requirements", "1.0.0", grant()) == preview
    assert workflows.preview(state.root, "expert-review", "1.0.0", grant()) == before


@pytest.mark.parametrize("failure", ["invalid", "non-reviewer", "workflow", "join", "v2-version", "bool-version", "float-version", "unknown-version"])
def test_review_requirement_and_schema_version_constraints_on_unified_v1(base, failure):
    state, agent, directory = base
    node = {**leaf("review", agent), "review_requirement": "advisory"}
    doc = definition("bad-requirement", [node])
    if failure == "invalid":
        doc["nodes"][0]["review_requirement"] = "ignore-errors"
    elif failure == "non-reviewer":
        doc["nodes"][0]["role"] = "implementer"
    elif failure == "workflow":
        sub = imported(base, definition("sub", [leaf("review", agent)]))
        doc["nodes"] = [{**child("review", ref(sub, "workflow")), "review_requirement": "advisory"}]
    elif failure == "join":
        doc["nodes"].append({"id": "gather", "join": "all", "depends_on": ["review"],
                             "review_requirement": "advisory"})
    elif failure == "v2-version":
        doc["schema_version"] = 2
    elif failure == "bool-version":
        doc["schema_version"] = True
    elif failure == "float-version":
        doc["schema_version"] = 1.0
    else:
        doc["schema_version"] = 3
    registered = workflows.definitions(state)
    with pytest.raises(ValueError, match="Workflow definition"):
        workflows.import_bundle(state, write_bundle(directory / "invalid", doc))
    assert workflows.definitions(state) == registered


def completion_definition(agent):
    leaves = [{**leaf(name, agent), "review_requirement": "required"} for name in ("dependency", "structure")]
    doc = definition("branch-completion", [
        *leaves, {"id": "gather", "join": "all", "depends_on": ["dependency", "structure"]},
    ])
    doc.update(outputs={
        "structure": {"node": "structure", "output": "result"},
        "review": {"node": "gather", "output": "result"},
    }, completion={"continue_after_failure": ["dependency"], "optional_outputs": ["review"]})
    return doc


@pytest.mark.parametrize("field,values,message", [
    ("continue_after_failure", ["missing"], "direct Agent"),
    ("continue_after_failure", ["gather"], "direct Agent"),
    ("optional_outputs", ["missing"], "unknown output"),
    ("optional_outputs", ["review", "structure"], "at least one required output"),
])
def test_graph_completion_rejects_unknown_or_unsuitable_declarations(base, field, values, message):
    state, agent, directory = base
    doc = completion_definition(agent)
    doc["completion"][field] = values
    source = write_bundle(directory / "invalid-completion", doc)
    with pytest.raises(ValueError, match=message):
        workflows.inspect_bundle(source)
    with pytest.raises(ValueError, match=message):
        workflows.import_bundle(state, source)
    assert workflows.definitions(state) == []


def test_graph_completion_is_frozen_for_the_standalone_root_only(base):

    state, agent, directory = base
    doc = completion_definition(agent)
    default = {key: value for key, value in doc.items() if key != "completion"}
    original = imported(base, default)
    old = workflows.prepare_manifest(state.root, doc["id"], doc["version"], grant(), directory / "old")

    doc["version"] = "1.0.1"
    updated = imported(base, doc)
    frozen = workflows.prepare_manifest(state.root, doc["id"], doc["version"], grant(), directory / "new")
    checked = workflows.inspect_manifest(directory / "new", material=True)
    graph = checked["composition"]
    assert checked["digest"] == frozen["digest"] != old["digest"]
    assert graph["instances"][0]["completion"] == {
        "continue_after_failure": ["root/dependency"], "optional_outputs": ["review"],
    }
    assert graph["instances"][0]["outputs"] == doc["outputs"]
    assert workflows.inspect_manifest(directory / "old")["manifest"]["root"]["digest"] == original["digest"]

    nested = definition("nested-completion", [child("inner", ref(updated, "workflow"))])
    nested["outputs"]["result"]["output"] = "structure"
    with pytest.raises(ValueError, match="Only the root workflow.*root/inner"):
        imported(base, nested)


def test_named_fields_validate_sources_and_expose_the_exact_standalone_route(base):

    state, agent, directory = base
    first, second = leaf('first', agent), leaf('second', agent)
    for node in (first, second):
        node['review_requirement'] = 'required'
    second.update(depends_on=['first'], inputs={'task': {'fields': {
        'request': {'input': 'task'}, 'review': {'node': 'first', 'output': 'result'}}}})
    doc = definition('named-input-fields', [first, second])
    for impossible, message in (({'input': 'unknown'}, 'Unknown Workflow input port'),
                                ({'node': 'first', 'output': 'unknown'}, 'Unknown or non-dependent Workflow output')):
        invalid = deepcopy(doc)
        invalid['nodes'][1]['inputs']['task']['fields']['review'] = impossible
        with pytest.raises(ValueError, match=message):
            imported(base, invalid)
    invalid = deepcopy(doc)
    invalid['nodes'][1]['depends_on'] = []
    with pytest.raises(ValueError, match='Unknown or non-dependent Workflow output'):
        imported(base, invalid)
    invalid['nodes'][1]['inputs']['task']['input'] = 'task'
    with pytest.raises(ValueError):
        workflows.inspect_bundle(write_bundle(directory / 'ambiguous', invalid))
    duplicate = write_bundle(directory / 'duplicate', doc) / 'workflow.json'
    raw = duplicate.read_text(encoding='utf-8')
    duplicate.write_text(raw.replace('"fields": {', '"fields": {"review": {"input": "task"},', 1),
                         encoding='utf-8')
    with pytest.raises(ValueError, match='Duplicate JSON key.*review'):
        workflows.inspect_bundle(duplicate.parent)

    imported(base, doc)
    manifest = directory / 'named-manifest'
    workflows.prepare_manifest(state.root, doc['id'], doc['version'], grant(), manifest)
    assert workflows.inspect_manifest(manifest, material=True)['composition']['instances']


def test_repeated_references_are_distinct_instances_and_preserve_ancestor_sources(base):
    state, agent, _ = base
    sub = imported(base, definition("sub", [leaf("review", agent)]), "Sub instructions.\n")
    outer = imported(base, definition("outer", [child("first", ref(sub, "workflow")), child("second", ref(sub, "workflow"))]),
                     "Root instructions.\n")
    result = workflows.preview(state.root, "outer", "1.0.0", grant(concurrency=1))
    agents = [item for item in result["instances"] if item["kind"] == "agent"]
    assert [item["path"] for item in agents] == ["root/first/review", "root/second/review"]
    for item in agents:
        assert item["prompt"].index("Root instructions.") < item["prompt"].index("Sub instructions.")
        assert [scope["limit"] for scope in item["concurrency_scopes"]] == [1, 4, 4]
        assert all(source["instance"] in ("root", item["parent"], item["path"])
                   for material in item["resources"] for source in material["sources"])
    assert agents[0]["prompt_sha256"] != agents[1]["prompt_sha256"]
    assert outer["definition"]["nodes"][0]["ref"] == outer["definition"]["nodes"][1]["ref"]


def test_compilation_resolves_each_complete_reference_once_and_rechecks_the_next_preview(base, monkeypatch):
    state, agent, _ = base
    sub = imported(base, definition("sub", [leaf("review", agent)]), "Complete shared child instructions.\n")
    imported(base, definition("outer", [child("first", ref(sub, "workflow")), child("second", ref(sub, "workflow"))]))
    library_type = type(workflows.library(state.root))
    original = library_type.get
    reads = []

    def observed(store, identity, version, *, material=False):
        reads.append((store.kind, identity, version, material))
        return original(store, identity, version, material=material)

    monkeypatch.setattr(library_type, "get", observed)
    first = workflows.preview(state.root, "outer", "1.0.0", grant())
    expected = {(item["ref"]["kind"], item["ref"]["id"], item["ref"]["version"], True)
                for item in first["instances"] if "ref" in item}
    assert len(reads) == len(expected) and set(reads) == expected
    reads.clear()
    assert workflows.preview(state.root, "outer", "1.0.0", grant()) == first
    assert len(reads) == len(expected) and set(reads) == expected
    (Path(sub["path"]) / "instructions.md").write_text("Changed shared child instructions.\n", encoding="utf-8")
    with pytest.raises(ValueError, match="SHA256 mismatch|identity changed"):
        workflows.preview(state.root, "outer", "1.0.0", grant())


@pytest.mark.parametrize("failure", ["missing-ref", "digest", "repeated-digest", "role", "input", "output", "not-dependent", "child-input"])
def test_unresolvable_references_and_port_bindings_never_publish(base, failure):
    state, agent, directory = base
    doc = definition("broken", [leaf("first", agent), leaf("second", agent)])
    if failure == "missing-ref":
        doc["nodes"][0]["ref"] = {**agent, "id": "absent"}
    elif failure == "digest":
        doc["nodes"][0]["ref"] = {**agent, "digest": "0" * 64}
    elif failure == "repeated-digest":
        doc["nodes"][1]["ref"] = {**agent, "digest": "0" * 64}
    elif failure == "role":
        doc["nodes"][0]["role"] = "implementer"
    elif failure == "input":
        doc["nodes"][0]["inputs"]["task"] = {"input": "absent"}
    elif failure == "output":
        doc["outputs"]["result"]["output"] = "absent"
    elif failure == "not-dependent":
        doc["nodes"][1]["inputs"]["task"] = {"node": "first", "output": "result"}
    else:
        del doc["nodes"][0]["inputs"]["task"]
    with pytest.raises(ValueError):
        workflows.import_bundle(state, write_bundle(directory / "broken", doc))
    assert workflows.definitions(state) == [] and not (state.root / "workflow-definitions").exists()


@pytest.mark.parametrize("failure", ["cycle", "duplicate", "unknown", "join-empty", "version", "limit-bool", "unknown-field"])
def test_local_graph_and_schema_are_checked_without_library_access(base, failure):
    _, agent, directory = base
    doc = definition("broken", [leaf("first", agent), leaf("second", agent)])
    if failure == "cycle":
        doc["nodes"][0]["depends_on"] = ["second"]
        doc["nodes"][1]["depends_on"] = ["first"]
    elif failure == "duplicate":
        doc["nodes"][1]["id"] = "first"
    elif failure == "unknown":
        doc["nodes"][0]["depends_on"] = ["absent"]
    elif failure == "join-empty":
        doc["nodes"] = [{"id": "first", "join": "all", "depends_on": []}]
    elif failure == "version":
        doc["schema_version"] = True
    elif failure == "limit-bool":
        doc["limits"]["instances"] = True
    else:
        doc["python_expression"] = "arbitrary()"
    with pytest.raises(ValueError):
        workflows.inspect_bundle(write_bundle(directory / "broken", doc))


@pytest.mark.parametrize("access,value", [("read", ["workspace-private"]), ("write", ["workspace"]),
                                         ("shell", True), ("network", ["https://api.example.com"])])
def test_descendants_cannot_broaden_any_permission(base, access, value):
    _, agent, _ = base
    doc = definition("escalation", [leaf("review", agent)])
    doc["nodes"][0]["permissions"][access] = value
    with pytest.raises(ValueError, match="Permission"):
        imported(base, doc)


@pytest.mark.parametrize("access,value", [("read", ["workspace-other"]), ("write", ["definitions"]),
                                         ("read", ["workspace/../private"]), ("network", ["https://user@api.example.com"]),
                                         ("network", ["https://api.example.com/path"]), ("network", ["https://api.example.com:99999"])])
def test_permission_mounts_paths_and_network_origins_have_unambiguous_meaning(base, access, value):
    _, agent, directory = base
    doc = definition("bad-permissions", [leaf("review", agent)])
    doc["permissions"][access] = value
    with pytest.raises(ValueError):
        workflows.inspect_bundle(write_bundle(directory / "bad-permissions", doc))


@pytest.mark.parametrize("access,value", [
    ("read", ["definitions/agent"]), ("read", ["definitions/agent/architecture-reviewer"]),
    ("read", ["definitions/workflow/Bad-ID/1.0.0"]), ("read", ["definitions/agent/architecture-reviewer/latest"]),
    ("network", ["https://*.example.com"]), ("network", ["https://api example.com"]),
    ("network", ["https://api.example.com:"]), ("network", ["https://api.example.com:443"]),
])
def test_illegal_definition_scopes_and_network_origins_rejected_for_definition_and_explicit_grant(base, access, value):
    state, agent, directory = base
    doc = definition("strict", [leaf("review", agent)])
    imported(base, doc)
    invalid_grant = grant()
    invalid_grant["permissions"][access] = value
    with pytest.raises(ValueError, match="Permission|Network"):
        workflows.preview(state.root, "strict", "1.0.0", invalid_grant)
    doc["permissions"][access] = value
    doc["nodes"][0]["permissions"][access] = value
    with pytest.raises(ValueError, match="Permission|Network"):
        workflows.import_bundle(state, write_bundle(directory / "invalid", doc))
    assert len(workflows.definitions(state)) == 1


def test_exact_version_scopes_dns_and_ip_origins_remain_supported(base):
    state, _, stage = base
    agent = analysis_agent(state, stage, "planner")
    doc = definition("strict", [{**leaf("plan", agent), "role": "planner"}])
    permissions = {**READ, "read": ["workspace/src", "definitions/agent/test-planner/1.0.0"],
                   "network": ["https://api.example.com", "http://localhost:8765", "http://127.0.0.1", "https://[::1]:8443"]}
    doc["permissions"] = deepcopy(permissions)
    doc["nodes"][0]["permissions"] = deepcopy(permissions)
    imported(base, doc)
    actual = workflows.preview(state.root, "strict", "1.0.0", {**grant(), "permissions": permissions})
    assert actual["instances"][-1]["permissions"] == permissions


def test_narrowing_read_cannot_remove_required_inherited_material_even_when_agent_itself_is_readable(base):
    _, agent, _ = base
    doc = definition("inherited", [leaf("review", agent)])
    doc["nodes"][0]["permissions"]["read"] = ["definitions/agent/architecture-reviewer/1.0.0"]
    with pytest.raises(ValueError, match="Required inherited resource is not readable"):
        imported(base, doc, "Mandatory inherited material.\n")


@pytest.mark.parametrize("collision", ["id", "skill-name", "identical-skill"])
def test_resource_identity_and_real_skill_loading_name_conflicts(base, collision):
    state, agent, directory = base
    doc = definition("resources", [leaf("review", agent)])
    source = write_bundle(directory / "resources", doc)
    if collision == "id":
        (source / "other.md").write_text("Different instructions.\n")
        doc["resources"] = [{"id": "initial-instructions", "kind": "instructions", "path": "other.md",
                             "sha256": hashlib.sha256((source / "other.md").read_bytes()).hexdigest()}]
    else:
        skill = source / "skills/architecture-evidence"
        shutil.copytree(EXAMPLES / "agents/architecture-reviewer/skills/architecture-evidence", skill)
        if collision == "skill-name":
            with (skill / "SKILL.md").open("a", encoding="utf-8") as stream:
                stream.write("\nExtra instructions.\n")
        doc["resources"] = [{"id": "other-logical-id", "kind": "skill", "path": "skills/architecture-evidence",
                             "digest": skill_assets.digest_tree(skill)[0]}]
    write_bundle(source, doc)
    if collision != "identical-skill":
        with pytest.raises(ValueError, match="conflict"):
            workflows.import_bundle(state, source)
    else:
        workflows.import_bundle(state, source)
        result = workflows.preview(state.root, "resources", "1.0.0", grant())
        materials = result["instances"][-1]["resources"]
        skills = [item for item in materials if item["kind"] == "skill"]
        assert len(skills) == 1 and skills[0]["ids"] == ["other-logical-id", "architecture-evidence"]
        assert len(skills[0]["sources"]) == 2


def test_every_ancestor_and_the_project_bound_expansion_and_static_prompt_bytes(base):
    state, agent, _ = base
    sub = imported(base, definition("sub", [leaf("review", agent)]))
    imported(base, definition("outer", [child("one", ref(sub, "workflow")), child("two", ref(sub, "workflow"))]))
    result = workflows.preview(state.root, "outer", "1.0.0", grant())
    assert result["usage"]["instances"] == 5
    size = result["usage"]["material_bytes"]
    assert workflows.preview(state.root, "outer", "1.0.0", grant(material_bytes=size))["usage"] == result["usage"]
    for small in ({"depth": 2}, {"instances": 4}, {"material_bytes": size - 1}):
        with pytest.raises(ValueError, match="budget exceeded"):
            workflows.preview(state.root, "outer", "1.0.0", grant(**small))
    too_small = definition("local-limit", [leaf("review", agent)])
    too_small["limits"]["instances"] = 1
    with pytest.raises(ValueError, match="budget exceeded"):
        imported(base, too_small)


def test_new_parent_and_child_revision_can_raise_permissions_together_without_changing_old_root(base):
    state, agent, _ = base
    subdoc = definition("sub", [leaf("review", agent)])
    sub = imported(base, subdoc)
    rootdoc = definition("outer", [child("review", ref(sub, "workflow"))])
    imported(base, rootdoc)
    old = workflows.preview(state.root, "outer", "1.0.0", grant())
    subdoc["version"] = "1.0.1"
    for permissions in (subdoc["permissions"], subdoc["nodes"][0]["permissions"]):
        permissions["write"] = ["workspace/src"]
    newer_sub = imported(base, subdoc)
    rootdoc["version"] = "1.0.1"
    rootdoc["nodes"][0]["ref"] = ref(newer_sub, "workflow")
    with pytest.raises(ValueError, match="Permission exceeds"):
        imported(base, rootdoc)
    rootdoc["permissions"]["write"] = ["workspace/src"]
    imported(base, rootdoc)
    with pytest.raises(ValueError, match="Permission exceeds"):
        workflows.preview(state.root, "outer", "1.0.1", grant())
    updated_grant = grant()
    updated_grant["permissions"]["write"] = ["workspace/src"]
    new = workflows.preview(state.root, "outer", "1.0.1", updated_grant)
    assert new["instances"][-1]["permissions"]["write"] == ["workspace/src"]
    assert workflows.preview(state.root, "outer", "1.0.0", grant()) == old
    assert new["preview_sha256"] != old["preview_sha256"]


def test_workflow_versions_export_and_offline_backup_preserve_the_complete_reference_tree(base):
    state, agent, directory = base
    bundle = imported(base, definition("review", [leaf("review", agent)]), "Persistent instructions.\n")
    expected = workflows.preview(state.root, "review", "1.0.0", grant())
    exported = workflows.export(state, "review", "1.0.0", directory / "export")
    assert exported["digest"] == bundle["digest"]
    assert workflows.import_bundle(state, Path(exported["destination"])) == bundle
    changed = deepcopy(bundle["definition"])
    changed["description"] = "Different same-version content"
    with pytest.raises(ValueError, match="new version"):
        imported(base, changed)
    archive = directory / "backup"
    assert backups.create(state.root, archive, offline=True)["workflow_definitions"] == 1
    shutil.rmtree(state.root)
    backups.restore(state.root, archive, offline=True)
    assert workflows.preview(state.root, "review", "1.0.0", grant()) == expected
    # Even a self-consistent local object/index cannot mask a broken cross-library reference.
    object_path = Path(bundle["path"])
    definition_path = object_path / "workflow.json"
    corrupted = json.loads(definition_path.read_text())
    corrupted["nodes"][0]["ref"]["digest"] = "0" * 64
    definition_path.write_text(json.dumps(corrupted))
    new_digest = digest_tree(object_path)[0]
    object_path.rename(object_path.with_name(new_digest))
    index = state.root / "workflow-definitions/index.json"
    document = json.loads(index.read_text())
    document["definitions"]["review"]["1.0.0"] = new_digest
    index.write_text(json.dumps(document))
    with pytest.raises(ValueError, match="reference digest mismatch"):
        backups.create(state.root, directory / "corrupt-backup", offline=True)


def test_failed_first_workflow_publication_leaves_no_library_and_can_retry(base, monkeypatch):
    state, agent, directory = base
    source = write_bundle(directory / "review", definition("review", [leaf("review", agent)]))
    original = os.replace
    def interrupted(path, destination):
        if Path(destination).name == "index.json":
            raise OSError("interrupted reference publication")
        return original(path, destination)
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupted)
        with pytest.raises(OSError, match="interrupted"):
            workflows.import_bundle(state, source)
    assert not (state.root / "workflow-definitions").exists()
    assert backups.create(state.root, directory / "after-interruption", offline=True)["workflow_definitions"] == 0
    first = workflows.import_bundle(state, source)
    assert workflows.import_bundle(state, source) == first


@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_nested_history_is_readable_but_new_admission_is_rejected_after_policy_change(base, monkeypatch, damage):
    state, agent, directory = base
    sub = imported(base, definition("sub", [leaf("review", agent)]), "Child instructions.\n")
    outer = imported(base, definition("outer", [child("child", ref(sub, "workflow"))]), "Parent instructions.\n")
    expected = workflows.get(state, "outer", "1.0.0", material=True)
    listing = workflows.definitions(state)
    workflows.preview(state.root, "outer", "1.0.0", grant())
    indexes = {kind: (state.root / f"{kind}-definitions/index.json").read_bytes() for kind in ("agent", "workflow")}
    from ergora.configuration import bindings as layer_bindings

    def reject(role, binding, **kwargs):
        raise ValueError("Current policy rejects this binding")
    monkeypatch.setattr(layer_bindings, "validate_agent_binding", reject)
    assert workflows.get(state, "outer", "1.0.0", material=True) == expected
    assert workflows.definitions(state) == listing and workflows.verify_store(state.root) == 2
    exported = directory / "export"
    assert workflows.export(state, "outer", "1.0.0", exported)["digest"] == outer["digest"]
    assert digest_tree(exported)[0] == outer["digest"]
    for operation in (lambda: workflows.preview(state.root, "outer", "1.0.0", grant()),
                      lambda: workflows.import_bundle(state, exported),
                      lambda: workflows.library(state.root).import_bundle(exported)):
        with pytest.raises(ValueError, match="Current policy"):
            operation()
    archive = directory / "backup"
    assert backups.create(state.root, archive, offline=True)["workflow_definitions"] == 2
    backups.verify(archive)
    state.root.rename(directory / "kept-original")
    backups.restore(state.root, archive, offline=True)
    assert workflows.get(state, "outer", "1.0.0", material=True) == expected
    assert all((state.root / f"{kind}-definitions/index.json").read_bytes() == content for kind, content in indexes.items())
    with pytest.raises(ValueError, match="Current policy"):
        workflows.preview(state.root, "outer", "1.0.0", grant())
    # A removed backend does not hide damage in the retained reference tree.
    stored = agent_definitions.get(state, agent["id"], agent["version"])
    if damage == "missing":
        shutil.rmtree(stored["path"])
    else:
        (Path(stored["path"]) / "instructions.md").write_text("Changed historical content", encoding="utf-8")
    with pytest.raises((OSError, ValueError)) as failure:
        backups.create(state.root, directory / "corrupt-backup", offline=True)
    assert "Current policy" not in str(failure.value) and not (directory / "corrupt-backup").exists()


def test_cli_check_and_failed_preview_do_not_create_state(tmp_path):
    absent = tmp_path / "absent"
    def cli(*arguments):
        return subprocess.run([sys.executable, "-m", "ergora", "--home", str(absent), "workflow", *arguments],
                              capture_output=True, text=True, encoding="utf-8", timeout=30)
    checked = cli("plumbing", "check", str(EXAMPLES / "composition/parallel-review"), "--material")
    assert checked.returncode == 0, checked.stderr
    assert json.loads(checked.stdout)["resources"][0]["text"] and not absent.exists()
    missing = cli("preview", "parallel-review", "1.0.0", "--grant", str(EXAMPLES / "composition/preview-grant.json"))
    assert missing.returncode == 2 and "Unknown Workflow definition" in missing.stderr and not absent.exists()


def test_prepared_input_retains_every_ancestor_skill_tree_and_is_independent_of_source_state(base, monkeypatch, capsys):
    from ergora.interfaces.cli import main

    state, agent, directory = base
    sub = imported(base, definition("sub", [leaf("review", agent)]), "Child instructions.\n")
    root_source = write_bundle(directory / "outer", definition("outer", [child("child", ref(sub, "workflow"))]),
                               "Parent instructions.\n")
    skill = root_source / "skills/kernel-measurement"
    shutil.copytree(EXAMPLES / "agents/kernel-implementer/skills/kernel-measurement", skill)
    doc = json.loads((root_source / "workflow.json").read_text())
    doc["resources"].append({"id": "parent-measurement", "kind": "skill", "path": "skills/kernel-measurement",
                             "digest": digest_tree(skill)[0]})
    (root_source / "workflow.json").write_text(json.dumps(doc), encoding="utf-8")
    workflows.import_bundle(state, root_source)
    indexes = {kind: (state.root / f"{kind}-definitions/index.json").read_bytes() for kind in ("agent", "workflow")}
    raw_task = b"\xef\xbb\xbf" + "Check structure. 核对结构。\r\n".encode()
    prepared = workflows.prepare_input(state.root, "outer", "1.0.0", "root/child/review", grant(), raw_task,
                                       directory / "prepared", 30000)
    checked = workflows.inspect_input(directory / "prepared", material=True)
    assert checked["request"]["execution_authorized"] is False and checked["digest"] == prepared["digest"]
    assert checked["prompt"].index("Parent instructions.") < checked["prompt"].index("Child instructions.")
    assert (skill / "SKILL.md").read_text() in checked["prompt"] and "Check structure. 核对结构。\r\n" in checked["prompt"]
    assert (directory / "prepared/task.txt").read_bytes() == raw_task
    copied_skill = next((directory / "prepared/assets/workflow-definitions/objects").glob("*/skills/kernel-measurement"))
    assert digest_tree(copied_skill) == digest_tree(skill)
    size = checked["request"]["prompt_bytes"]
    assert size == len(checked["prompt"].encode("utf-8")) and size > len(checked["prompt"])
    assert workflows.prepare_input(state.root, "outer", "1.0.0", "root/child/review", grant(), raw_task,
                                   directory / "exact-limit", size)["request"]["prompt_bytes"] == size
    with pytest.raises(ValueError, match="input byte limit"):
        workflows.prepare_input(state.root, "outer", "1.0.0", "root/child/review", grant(), raw_task,
                                directory / "over-limit", size - 1)
    assert not (directory / "prepared/assets/ergora.sqlite3").exists()
    task = directory / "task.txt"
    task.write_bytes(raw_task)
    permissions = directory / "grant.json"
    permissions.write_text(json.dumps(grant()), encoding="utf-8")
    assert main(["--home", str(state.root), "workflow", "plumbing", "prepare", "outer", "1.0.0", "root/child/review",
                 "--grant", str(permissions), "--task", str(task), "--directory", str(directory / "cli-prepared"),
                 "--max-prompt-bytes", "30000"]) == 0
    assert json.loads(capsys.readouterr().out)["digest"] == checked["digest"]
    assert all((state.root / f"{kind}-definitions/index.json").read_bytes() == data for kind, data in indexes.items())
    from ergora.configuration import bindings as layer_bindings

    def reject(*args, **kwargs):
        raise ValueError("Current policy rejects the backend")
    monkeypatch.setattr(layer_bindings, "validate_agent_binding", reject)
    assert workflows.inspect_input(directory / "prepared")["digest"] == checked["digest"]
    with pytest.raises(ValueError, match="Current policy"):
        workflows.prepare_input(state.root, "outer", "1.0.0", "root/child/review", grant(), raw_task,
                                directory / "denied", 30000)
    shutil.rmtree(state.root)
    assert main(["--home", str(state.root), "workflow", "plumbing", "verify-input", str(directory / "cli-prepared"), "--material"]) == 0
    assert json.loads(capsys.readouterr().out)["prompt"] == checked["prompt"] and not state.root.exists()


@pytest.mark.parametrize("damage", ["task", "prompt", "composition", "asset", "extra", "schema"])
def test_prepared_input_recomputes_material_instead_of_trusting_claimed_hashes(base, damage):
    state, agent, directory = base
    imported(base, definition("review", [leaf("review", agent)]), "Required parent instructions.\n")
    target = directory / "prepared"
    workflows.prepare_input(state.root, "review", "1.0.0", "root/review", grant(), b"Review.", target, 30000)
    if damage == "task":
        (target / "task.txt").write_bytes(b"Different task.")
    elif damage == "prompt":
        (target / "prompt.txt").write_bytes(b"Material silently removed.")
        request = json.loads((target / "request.json").read_text())
        request["prompt_sha256"] = hashlib.sha256((target / "prompt.txt").read_bytes()).hexdigest()
        (target / "request.json").write_text(json.dumps(request), encoding="utf-8")
    elif damage == "composition":
        (target / "composition.json").write_bytes(b"null")
    elif damage == "asset":
        stored = next((target / "assets/agent-definitions/objects").glob("*/instructions.md"))
        stored.write_bytes(b"Different historical instructions.")
    elif damage == "extra":
        (target / "unrelated.txt").write_bytes(b"Not part of this input")
    else:
        request = json.loads((target / "request.json").read_text())
        request["schema_version"] = True
        (target / "request.json").write_text(json.dumps(request), encoding="utf-8")
    with pytest.raises(ValueError):
        workflows.inspect_input(target)


@pytest.mark.parametrize("failure", ["workflow", "missing", "capacity", "zero", "bool", "empty", "nul", "encoding", "existing", "store"])
def test_invalid_input_never_publishes_a_partial_bundle(base, failure):
    state, agent, directory = base
    imported(base, definition("review", [leaf("review", agent)]))
    selected, task, limit = "root/review", b"Review.", 30000
    target = directory / "prepared"
    if failure == "workflow":
        selected = "root"
    elif failure == "missing":
        selected = "root/absent"
    elif failure == "capacity":
        limit = 1
    elif failure == "zero":
        limit = 0
    elif failure == "bool":
        limit = True
    elif failure == "empty":
        task = b" \n"
    elif failure == "nul":
        task = b"bad\0task"
    elif failure == "encoding":
        task = b"\xff"
    elif failure == "existing":
        target.mkdir()
    else:
        target = state.root / "agent-definitions/inside-library"
    with pytest.raises(ValueError):
        workflows.prepare_input(state.root, "review", "1.0.0", selected, grant(), task, target, limit)
    assert target.exists() == (failure == "existing")
    assert not list(target.parent.glob(".composition-bundle-*"))


def test_input_copy_failure_cleans_the_entire_staged_bundle(base, monkeypatch):
    state, agent, directory = base
    imported(base, definition("review", [leaf("review", agent)]))
    original = agent_definitions.library(state.root).__class__.import_bundle
    def interrupted(store, source):
        result = original(store, source)
        if store.kind == "workflow":
            raise OSError("interrupted input copy")
        return result
    monkeypatch.setattr(agent_definitions.library(state.root).__class__, "import_bundle", interrupted)
    with pytest.raises(OSError, match="interrupted input copy"):
        workflows.prepare_input(state.root, "review", "1.0.0", "root/review", grant(), b"Review.", directory / "prepared", 30000)
    assert not (directory / "prepared").exists() and not list(directory.glob(".composition-bundle-*"))
    assert workflows.preview(state.root, "review", "1.0.0", grant())["usage"]["instances"] == 2


def test_input_aggregate_asset_limit_is_bounded_across_individually_valid_packages(base):
    state, agent, directory = base
    nodes = []
    for number in range(3):
        path = directory / f"agent-{number}"
        shutil.copytree(EXAMPLES / "agents/architecture-reviewer", path)
        (path / "attachment.bin").write_bytes(b"x" * 3_400_000)
        doc = json.loads((path / "agent.json").read_text())
        doc["id"] = f"reviewer-{number}"
        (path / "agent.json").write_text(json.dumps(doc), encoding="utf-8")
        saved = agent_definitions.import_bundle(state, path)
        nodes.append(leaf(f"review-{number}", ref(saved, "agent")))
    imported(base, definition("review", nodes))
    with pytest.raises(ValueError, match="10 MB"):
        workflows.prepare_input(state.root, "review", "1.0.0", "root/review-0", grant(), b"Review.", directory / "prepared", 30000)
    assert not (directory / "prepared").exists() and not list(directory.glob(".composition-bundle-*"))


@pytest.mark.parametrize("field,value", [("schema_version", True), ("executable", 0), ("instances", 2.0)])
def test_input_composition_preserves_json_types(base, field, value):
    state, agent, directory = base
    imported(base, definition("review", [leaf("review", agent)]))
    target = directory / "prepared"
    workflows.prepare_input(state.root, "review", "1.0.0", "root/review", grant(), b"Review.", target, 30000)
    path = target / "composition.json"
    document = json.loads(path.read_text())
    if field == "instances":
        document["usage"][field] = value
    else:
        document[field] = value
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match="differs"):
        workflows.inspect_input(target)


def test_input_verification_rejects_index_changes_during_compilation(base, monkeypatch):
    state, agent, directory = base
    imported(base, definition("review", [leaf("review", agent)]))
    target = directory / "prepared"
    workflows.prepare_input(state.root, "review", "1.0.0", "root/review", grant(), b"Review.", target, 30000)
    original = workflows._Compilation.compile
    def changing(compilation, document):
        path = target / "assets/workflow-definitions/index.json"
        path.write_bytes(path.read_bytes() + b"\n")
        return original(compilation, document)
    monkeypatch.setattr(workflows._Compilation, "compile", changing)
    with pytest.raises(ValueError, match="changed during verification"):
        workflows.inspect_input(target)


def test_input_publish_keeps_a_concurrently_created_empty_destination(base, monkeypatch):
    state, agent, directory = base
    imported(base, definition("review", [leaf("review", agent)]))
    original = workflows.publish_directory
    created = []
    def competing(staged, destination):
        destination.mkdir()
        created.append(destination.stat().st_ino)
        original(staged, destination)
    monkeypatch.setattr(workflows, "publish_directory", competing)
    target = directory / "prepared"
    with pytest.raises(FileExistsError):
        workflows.prepare_input(state.root, "review", "1.0.0", "root/review", grant(), b"Review.", target, 30000)
    assert target.stat().st_ino == created[0] and not list(target.iterdir())
    assert not list(directory.glob(".composition-bundle-*"))


@pytest.mark.parametrize("final_files", [500, 501])
def test_input_file_limit_counts_published_assets_without_temporary_locks(base, final_files):
    state, agent, directory = base
    source = write_bundle(directory / "review", definition("review", [leaf("review", agent)]))
    # Four input files, two library indexes, one Workflow entry and the referenced Agent tree.
    agent_files = len(agent_definitions.get(state, agent["id"], agent["version"])["files"])
    for number in range(final_files - 7 - agent_files):
        (source / f"attachment-{number}.txt").write_bytes(b"")
    workflows.import_bundle(state, source)
    target = directory / "prepared"
    if final_files == 500:
        workflows.prepare_input(state.root, "review", "1.0.0", "root/review", grant(), b"Review.", target, 30000)
        assert len(digest_tree(target)[1]) == 500
    else:
        with pytest.raises(ValueError, match="500 files"):
            workflows.prepare_input(state.root, "review", "1.0.0", "root/review", grant(), b"Review.", target, 30000)
        assert not target.exists()
    assert not list(directory.glob(".composition-bundle-*"))


@pytest.mark.parametrize("damage", ["body", "missing", "extra", "ordinal", "uri", "size", "name", "prompt"])
def test_sealed_operator_evidence_requires_its_exact_manifest_and_members(base, damage):
    state, agent, directory = base
    imported(base, definition("review", [leaf("review", agent)]))
    target = directory / "prepared"
    evidence = workflows.OperatorEvidence("metrics.txt", "\ufeff耗时\r\n".encode())
    original = workflows.prepare_input(state.root, "review", "1.0.0", "root/review", grant(), b"Inspect.",
                                       target, 30_000, operator_evidence=(evidence, evidence))
    request = original["request"]
    first, second = request["operator_evidence"]
    member = target / "assets" / first["uri"]
    assert member.read_bytes() == evidence.content
    assert workflows.inspect_input(target)["digest"] == original["digest"]
    if damage == "body":
        member.write_bytes(b"x" * len(evidence.content))
    elif damage == "missing":
        member.unlink()
    elif damage == "extra":
        member.with_name("extra.txt").write_bytes(evidence.content)
    elif damage == "prompt":
        (target / "prompt.txt").write_bytes(b"Changed prompt")
    else:
        first[damage] = {"ordinal": 2, "uri": second["uri"], "size": len(evidence.content) + 1, "name": "../host"}[damage]
        (target / "request.json").write_text(json.dumps(request), encoding="utf-8")
    with pytest.raises(ValueError):
        workflows.inspect_input(target)


def test_empty_operator_evidence_preserves_direct_input_identity(base):
    state, agent, directory = base
    imported(base, definition("review", [leaf("review", agent)]))
    args = (state.root, "review", "1.0.0", "root/review", grant(), b"Inspect.")
    plain = workflows.prepare_input(*args, directory / "plain", 30_000)
    empty = workflows.prepare_input(*args, directory / "empty", 30_000, operator_evidence=())
    assert plain["digest"] == empty["digest"]
    assert "operator_evidence" not in empty["request"] and "leaf_scope_note" not in empty["request"]
    assert workflows.LEAF_SCOPE_NOTE.encode() not in (directory / "plain" / "prompt.txt").read_bytes()
    request = directory / "plain" / "request.json"
    forged = json.loads(request.read_bytes())
    forged["leaf_scope_note"] = True
    request.write_text(json.dumps(forged), encoding="utf-8")
    with pytest.raises(ValueError):
        workflows.inspect_input(directory / "plain")


@pytest.fixture
def shared_leaf(base):
    state, agent, root = base
    imported(base, definition("shared", [leaf("left", agent), leaf("right", agent)]))
    owner = root / "original"
    manifest = workflows.prepare_manifest(state.root, "shared", "1.0.0", grant(), owner / "manifest")
    raw = b"original evidence\r\n"
    item = workflows.OperatorEvidence("same.txt", raw)
    options = {"inventory_root": owner, "manifest_digest": manifest["digest"], "operator_evidence": (item, item)}

    def prepare(destination):
        return workflows.prepare_input_from_manifest(owner / "manifest", "root/left", b"Review.", destination,
                                                     30_000, **options)

    return owner, item, prepare


def test_manifest_reinspection_isolates_material_and_checks_empty_directories(shared_leaf):
    owner, _, _ = shared_leaf
    source = owner / "manifest"
    checked = workflows.inspect_manifest(source, material=True)
    checked["composition"]["instances"].clear()
    assert workflows.inspect_manifest(source, material=True)["composition"]["instances"]
    # An empty directory leaves the file digest unchanged.
    (source / "autopilot-owner.json").mkdir()
    with pytest.raises(ValueError, match="owner marker must be a regular file"):
        workflows.inspect_manifest(source)


def test_repeated_manifest_inspection_detects_changes_during_inventory(shared_leaf, monkeypatch):
    owner, _, _ = shared_leaf
    source = owner / "manifest"
    workflows.inspect_manifest(source)
    inventory = workflows._bundle_inventory

    def change_after_read(path):
        result = inventory(path)
        (source / "extra.txt").touch()
        return result

    monkeypatch.setattr(workflows, "_bundle_inventory", change_after_read)
    with pytest.raises(ValueError, match="changed during verification"):
        workflows.inspect_manifest(source)


@pytest.mark.parametrize(("sealed", "new_evidence"), [(False, False), (True, False), (True, True)])
def test_shared_input_rechecks_manifest_before_publication(shared_leaf, sealed, new_evidence):
    owner, _, prepare = shared_leaf
    if sealed:
        prepare(owner / "first")
    source = owner / "manifest"
    checked = workflows.inspect_manifest(source, material=True, include_inventory=True)
    member = source / "manifest.json"
    member.write_bytes(member.read_bytes() + b"\n")
    target = owner / "leaf"
    evidence = workflows.OperatorEvidence("new.txt", b"new operator evidence")
    with pytest.raises(ValueError, match="differs from its selected digest"):
        workflows.stage_manifest_input(checked, "root/left", b"Review.", target, 30_000,
                                        inventory_root=owner, manifest_digest=checked["digest"],
                                        operator_evidence=(evidence,) if new_evidence else ())
    assert not target.exists()
    assert not (owner / "attachments" / hashlib.sha256(evidence.content).hexdigest()).exists()
    assert (owner / ".attachment-manifest").exists() == sealed


def test_shared_evidence_publishes_once_under_contention_and_exports_portably(shared_leaf, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    owner, item, prepare = shared_leaf
    barrier = Barrier(3)

    def publish(index):
        barrier.wait(timeout=20)
        return prepare(owner / str(index))

    with ThreadPoolExecutor(max_workers=3) as pool:
        inputs = list(pool.map(publish, range(3)))
    assert len({doc["digest"] for doc in inputs}) == 1
    request = inputs[0]["request"]
    inventory = request["attachment_inventory"]
    first, second = request["operator_evidence"]
    a, b = (inventory["files"][entry["uri"]] for entry in (first, second))
    assert first["uri"] != second["uri"] and a["sources"] != b["sources"]
    assert a["relative_path"] == b["relative_path"] == "attachments/" + hashlib.sha256(item.content).hexdigest()
    assert [p.name for p in (owner / "attachments").iterdir() if not p.name.startswith(".")] == [a["sha256"]]
    exported = tmp_path / "export"
    result = workflows.export_input(Path(inputs[0]["path"]), exported)
    owner.rename(tmp_path / "offline")
    checked = workflows.inspect_input(exported, material=True)
    assert checked["digest"] == result["digest"] and "attachment_inventory" not in checked["request"]
    assert all((exported / "assets" / entry["uri"]).read_bytes() == item.content for entry in (first, second))
    assert checked["request"]["prompt_sha256"] == request["prompt_sha256"]


@pytest.mark.parametrize("change", ["traversal", "writable-source", "size", "digest", "replaced", "hardlink", "symlink"])
def test_shared_inventory_rejects_substituted_handles_and_objects(shared_leaf, change, tmp_path):
    owner, item, prepare = shared_leaf
    target = owner / "input"
    result = prepare(target)
    req = result["request"]
    uri = req["operator_evidence"][0]["uri"]
    handle = req["attachment_inventory"]["files"][uri]
    body = owner / handle["relative_path"]
    other = tmp_path / "same.txt"
    other.write_bytes(item.content)
    if change in ("traversal", "writable-source", "size", "digest"):
        if change in ("size", "digest"):
            handle["size" if change == "size" else "sha256"] = 1 if change == "size" else "0" * 64
        else:
            handle["relative_path"] = "../same.txt" if change == "traversal" else "same.txt"
            (owner / "same.txt").write_bytes(item.content)
        (target / "request.json").write_text(json.dumps(req), encoding="utf-8")
    else:
        body.chmod(0o600)
        body.unlink()
        if change == "replaced":
            body.write_bytes(b"X" * len(item.content))
            if os.name == "posix":
                body.chmod(0o400)
        elif change == "hardlink":
            os.link(other, body)
        else:
            try:
                body.symlink_to(other)
            except OSError as error:
                pytest.skip(f"Creating symlinks requires filesystem permission: {error}")
        with pytest.raises((OSError, ValueError)):
            prepare(owner / "next")
    with pytest.raises((OSError, ValueError)):
        workflows.inspect_input(target)


def test_compact_definition_attachments_reuse_frozen_objects_with_distinct_sources(base):
    state, agent, root = base
    source = write_bundle(root / "shared-skill", definition("shared", [leaf("review", agent)]))
    skill = source / "skills" / "guide"
    for folder, data in (("a", b"first"), ("b", b"other"), ("c", b"first")):
        (skill / folder).mkdir(parents=True)
        (skill / folder / "sample.txt").write_bytes(data)
    guide = b"---\nname: guide\ndescription: Read the data\n---\nSealed guidance\r\n"
    (skill / "SKILL.md").write_bytes(guide)
    document = json.loads((source / "workflow.json").read_bytes())
    document["resources"] = [{"id": "guide", "kind": "skill", "path": "skills/guide", "digest": digest_tree(skill)[0]}]
    (source / "workflow.json").write_text(json.dumps(document), encoding="utf-8")
    workflows.import_bundle(state, source)
    owner = root / "run"
    manifest = owner / "manifest"
    frozen = workflows.prepare_manifest(state.root, "shared", "1.0.0", grant(), manifest)
    selected = workflows.prepare_input_from_manifest(manifest, "root/review", b"Review.", owner / "leaf", 30_000,
        inventory_root=owner, manifest_digest=frozen["digest"], operator_evidence=(workflows.OperatorEvidence("sample.txt", b"first"),))
    files = selected["request"]["attachment_inventory"]["files"]
    a, b, c = [row for uri, row in sorted(files.items()) if uri.endswith("/sample.txt")]
    operator = files[selected["request"]["operator_evidence"][0]["uri"]]
    assert a["relative_path"] == c["relative_path"] == operator["relative_path"] != b["relative_path"]
    assert (owner / a["relative_path"]).read_bytes() == b"first"
    assert (owner / b["relative_path"]).read_bytes() == b"other"
    assert not (owner / "attachments").exists()
    assert guide in (owner / "leaf" / "prompt.txt").read_bytes()
    assert all(uri.startswith(("definitions/", "operator-evidence/")) for uri in files)
    canonical = owner / a["relative_path"]
    canonical.chmod(0o600)
    with pytest.raises(ValueError):
        workflows.inspect_input(owner / "leaf")
    with pytest.raises(ValueError):
        workflows.prepare_input_from_manifest(manifest, "root/review", b"Review.", owner / "other", 30_000,
                                               inventory_root=owner, manifest_digest=frozen["digest"])


def test_interrupted_object_publication_retries_the_single_original_file(shared_leaf, monkeypatch):
    owner, item, prepare = shared_leaf
    publish = workflows.publish_directory
    body = owner / "attachments" / hashlib.sha256(item.content).hexdigest()

    def interrupt(staged, destination):
        publish(staged, destination)
        if destination == body:
            raise OSError("Interrupted after exclusive rename")

    with monkeypatch.context() as patch:
        patch.setattr(workflows, "publish_directory", interrupt)
        with pytest.raises(OSError, match="exclusive rename"):
            prepare(owner / "first")
    assert not (owner / "first").exists()
    before = body.stat()
    assert before.st_nlink == 1
    result = prepare(owner / "second")
    assert body.read_bytes() == item.content
    assert os.path.samestat(before, body.stat()) and before.st_mtime_ns == body.stat().st_mtime_ns
    assert workflows.inspect_input(owner / "second")["digest"] == result["digest"]


@pytest.mark.parametrize("project", [False, True])
def test_bound_shared_skill_preserves_tree_and_scopes_handles_to_the_selected_instance(base, monkeypatch, project):
    state, agent, directory = base
    nodes = [leaf(name, agent) for name in ("inline", "indexed", "sibling")]
    common = "Instructions for all three reviewers."
    imported(base, definition("review", nodes), common)
    presets = directory / "presets"
    source = presets / "skills" / "guide"
    (source / "refs" / "empty").mkdir(parents=True)
    body = b"---\nname: guide\ndescription: Shared domain instructions\n---\nUse the exact reference.\n"
    (source / "SKILL.md").write_bytes(body)
    (source / "refs/common.md").write_text(common, encoding="utf-8")
    attachment = source / "refs" / "sample.bin"
    raw = b"\xff\x00example"
    attachment.write_bytes(raw)
    attachment.chmod(0o755)
    monkeypatch.setattr(workflows, "_PRESETS", presets)
    overlay = directory / "leaf-skills"
    digest = digest_tree(source)[0]
    selector = f"project:guide@{digest}" if project else "guide"
    workflows.stage_leaf_skills(overlay, {"root/inline": [selector], "root/indexed": [selector]},
                                indexed_leaves={"root/indexed"}, project_sources={selector: source} if project else None)
    owner = directory / "run"
    frozen = workflows.prepare_manifest(state.root, "review", "1.0.0", grant(), owner / "manifest", leaf_skill_root=overlay)
    tree = owner / "manifest/assets/leaf-skills/guide"
    assert digest == digest_tree(tree)[0]
    assert (tree / "refs/empty").is_dir()
    shutil.rmtree(presets)
    shutil.rmtree(overlay)

    uri = f"definitions/shared-skills/guide/{digest}/refs/sample.bin"
    for name in ("inline", "indexed", "sibling"):
        save = owner / name
        prepared = workflows.prepare_input_from_manifest(owner / "manifest", f"root/{name}", b"Review.", save, 30_000,
                                                         inventory_root=owner, manifest_digest=frozen["digest"])
        prompt = (save / "prompt.txt").read_bytes()
        assert (body in prompt) == (name != "sibling")
        assert (base64.b64encode(raw) in prompt) == (name == "inline")
        handles = prepared["request"]["attachment_inventory"]["files"]
        assert (uri in handles) == (name != "sibling")
        if name == "sibling":
            assert all("/leaf-skills/" not in item["relative_path"] for item in handles.values())
        if uri in handles:
            sources = handles[uri]["sources"]
            assert any(item["uri"] == uri for item in sources) == (name == "inline")
        if name == "indexed":
            assert workflows.read_attachment(owner, handles[uri]) == raw
            exported = workflows.export_input(save, directory / "export")
            assert "attachment_inventory" not in exported["request"]
            assert (directory / "export/prompt.txt").read_bytes() == prompt
            assert digest_tree(directory / "export/assets/leaf-skills/guide")[0] == digest


def test_project_skill_staging_checks_resolved_tree_against_selector(tmp_path):
    source = tmp_path / "guide"
    source.mkdir()
    (source / "SKILL.md").write_bytes(b"---\nname: guide\ndescription: Local instructions\n---\nCheck the inputs.")
    digest = digest_tree(source)[0]
    for name, pin, reason in (("other", digest, "name"), ("guide", "0" * 64, "tree")):
        selector = f"project:{name}@{pin}"
        with pytest.raises(ValueError, match=reason):
            workflows.stage_leaf_skills(tmp_path / f"stage-{name}", {"root/inline": [selector]},
                                        indexed_leaves=set(), project_sources={selector: source})


@pytest.mark.parametrize("target", ["root/job", "root/restricted"])
def test_shared_skill_requires_an_agent_instance_and_its_existing_read_grant(base, target):
    state, agent, directory = base
    reviewer = leaf("restricted", agent)
    reviewer["permissions"]["read"] = [f"definitions/agent/{agent['id']}/{agent['version']}"]
    job = {"id": "job", "depends_on": [], "operation": "tool", "capability": "job.local",
           "inputs": {"request": {"input": "task"}}}
    imported(base, definition("review", [job, reviewer]))
    overlay = directory / "leaf-skills"
    workflows.stage_leaf_skills(overlay, {target: ["ergora-pretraining-reviewer"]}, indexed_leaves=set())
    with pytest.raises(ValueError, match=r"existing Agent leaf: root/job|not readable at root/restricted"):
        workflows.prepare_manifest(state.root, "review", "1.0.0", grant(), directory / "manifest", leaf_skill_root=overlay)
    assert not (directory / "manifest").exists()


def test_shared_skill_freeze_refuses_nonregular_source_member(base, monkeypatch):
    _, _, directory = base
    presets = directory / "presets"
    skill = presets / "skills" / "guide"
    skill.mkdir(parents=True)
    original = directory / "external.md"
    original.write_text("external", encoding="utf-8")
    try:
        (skill / "SKILL.md").symlink_to(original)
    except OSError as error:
        pytest.skip(f"Creating symlinks requires filesystem permission: {error}")
    monkeypatch.setattr(workflows, "_PRESETS", presets)
    with pytest.raises(ValueError, match="symlink"):
        workflows.stage_leaf_skills(directory / "stage", {"root/review": ["guide"]}, indexed_leaves=set())


def test_role_invariants_reject_invalid_compilation_and_admission(base):
    from ergora.definitions import graph_contracts as graph

    state, _, _ = base
    from fixtures.workflow_support import trial_control_agents

    planner, writer, reviewer = trial_control_agents(state)
    writable = {**READ, "write": ["workspace"], "shell": True}
    proposal = {**leaf("draft", planner), "role": "experiment-planner"}
    change = {**leaf("change", writer), "role": "implementer", "permissions": writable, "depends_on": ["draft"]}
    audit = {**leaf("audit", reviewer), "depends_on": ["change"]}
    roles = {"planner": "root/draft", "writer": "root/change", "reviewer": "root/audit"}
    document = definition("trial", [proposal, change, audit])
    document.update(trial_roles=roles, permissions=writable)
    for idx, violation in enumerate(({"depends_on": []}, {"review_requirement": "advisory"})):
        bad = deepcopy(document)
        bad["id"] = f"broken-{idx}"
        bad["nodes"][-1].update(violation)
        with pytest.raises(ValueError, match="trial_roles"):
            imported(base, bad)
    nested = ref(imported(base, document), "workflow")
    with pytest.raises(ValueError, match="Only the root workflow"):
        imported(base, {**definition("outer", [child("inner", nested)]), "permissions": writable})
    compiled = workflows.preview(state.root, "trial", "1.0.0", {**grant(), "permissions": writable})
    leaves = graph.flatten_composition_leaves(compiled)
    plan, edit, judge = leaves
    ambiguous = [*leaves, {**judge, "path": "root/second"}]
    assert graph.resolve_trial_roles(ambiguous) is None
    assert graph.resolve_trial_roles(ambiguous, declared=roles) == graph.TrialRoles(**roles)
    assert graph.resolve_trial_roles(leaves) is None
    pair = {k: v for k, v in roles.items() if k != "planner"}
    assert graph.resolve_trial_roles(leaves, declared=pair) == graph.TrialRoles(**pair)
    blind = frozenset({plan["path"]})
    fork = [{**plan, "permissions": {**READ, "read": ["definitions"]}}, edit, judge]
    assert graph.admit_workflow_topology(
        fork, runtime_kind="optimization-loop", bindings={"trial_roles": pair}, blind_paths=blind,
    ) == graph.TrialRoles(**pair)
    for role in ("writer", "reviewer", "planner"):
        with pytest.raises(ValueError, match="trial_roles.*blind"):
            graph.resolve_trial_roles(fork, declared={**pair, role: plan["path"]}, blind_paths=blind)
    for invalid in ([plan, edit, {**judge, "ref": writer}], [*leaves, {**edit, "path": "root/other"}]):
        with pytest.raises(ValueError):
            graph.admit_workflow_topology(invalid, runtime_kind="optimization-loop", bindings=compiled)
    with pytest.raises(ValueError, match="blind"):
        graph.admit_workflow_topology(leaves, bindings=compiled, blind_paths=frozenset({plan["path"]}))
    with pytest.raises(ValueError, match="independent"):
        graph.admit_workflow_topology([plan, edit], runtime_kind="workspace-loop")
    with pytest.raises(ValueError, match="trial_roles"):
        graph.compiled_semantic_summary({**compiled, "trial_roles": {**roles, "writer": "root/missing"}})


def test_frozen_manifest_without_roles_or_stage_replays_unchanged(base):
    from ergora.autopilot.coordination import _scheduler
    from ergora.autopilot.inputs import _admission

    state, agent, directory = base
    doc = definition("unchanged", [leaf("audit", agent)])
    imported(base, doc)
    frozen = directory / "frozen"
    workflows.prepare_manifest(state.root, doc["id"], doc["version"], grant(), frozen)
    original = (frozen / "composition.json").read_bytes()
    composition = workflows.inspect_manifest(frozen, material=True)["composition"]
    assert not {"trial_roles", "benchmark_roles"}.intersection(composition)
    leaves = _scheduler.extract_leaves(composition)
    assert all("stage" not in item for item in (*leaves, *composition["instances"]))
    run = {"leaves": deepcopy(leaves), "admission": {}, "workflow": composition["root"], "config": {}}
    _admission.verify_manifest_roles(composition, run, leaves)
    assert (frozen / "composition.json").read_bytes() == original
    run["leaves"][0]["stage"] = "planning"
    with pytest.raises(ValueError, match="stage"):
        _admission.verify_manifest_roles(composition, run, leaves)
