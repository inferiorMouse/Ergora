"""Existing reviews are local context; their current facts never acknowledge a write."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from threading import Barrier

import pytest
from fixtures.review_support import (
    configure_review,
    make_packet_source,
)
from fixtures.review_support import (
    packet_commit as commit,
)
from fixtures.review_support import (
    packet_git as git,
)

import ergora.agents.review_requests as review_requests
import ergora.agents.runs as agent_runs
import ergora.configuration.projects as projects
import ergora.definitions.workflows as workflows
import ergora.interfaces.cli as cli
import ergora.issues.application as issues
import ergora.issues.backends as issue_backends
import ergora.issues.writebacks as issue_writebacks
import ergora.operations.backups as backups
import ergora.review.partitions as partitions
import ergora.review.sources as review_sources
from ergora.runtime.process import processes
from ergora.storage import candidate_exports as tasks
from ergora.storage.state import State


@pytest.fixture
def git_source(tmp_path):
    return make_packet_source(tmp_path)


@pytest.fixture
def review(remote, monkeypatch):
    original_inspect = tasks.inspect_export

    def inspect(*args, **kwargs):
        return {**original_inspect(*args, **kwargs), 'observed_at': '2026-11-11T00:00:00Z'}

    monkeypatch.setattr(tasks, 'inspect_export', inspect)
    return configure_review(remote)


def read_review(service):
    repository = {'native_id': 88, 'project': service.backend.binding['project']}
    if service.provider == 'github':
        repository['node_id'] = 'R_current_repo'
    return service.backend.read_review_request(repository, '11')


def test_explicit_review_read_uses_native_target_and_preserves_text_and_version_facts(review):
    result = read_review(review)
    request = result['review']
    assert request['number'] == '11' and request['native_id'] == 9007 and request['author_id'] == 99
    assert request['head'] == {'branch': review.remote_head_branch, 'sha': review.remote_head}
    assert request['base']['branch'] == review.remote_base_branch
    assert request['body'] == '/close\napproved is only context. 完整正文。'
    assert request['state'] == 'closed' and request['draft'] is False
    assert request['base']['response_sha'] == ('b' * 40 if review.provider == 'github' else None)
    assert result['response']['request_url'] == review.url + review.review_path
    assert result['context_only'] and len(review.calls) == 1 and review.calls[0]['method'] == 'GET'
    if review.provider == 'gitlab':
        review.review_document['diff_refs'] = {'base_sha': 'c' * 40, 'start_sha': 'd' * 40, 'head_sha': 'e' * 40}
        assert read_review(review)['review']['diff_refs'] == review.review_document['diff_refs']


@pytest.mark.parametrize('fault', ['route', 'fork', 'missing-repository', 'malformed-sha'])
def test_wrong_native_review_endpoint_cannot_be_returned_as_selected(review, fault):
    document = review.review_document
    if review.provider == 'github':
        if fault == 'route':
            document['number'] = 9007
        elif fault == 'fork':
            document['head']['repo']['id'] = 89
        elif fault == 'missing-repository':
            document['base']['repo'] = None
        else:
            document['head']['sha'] = 'short'
    elif fault == 'route':
        document['iid'] = 9007
    elif fault == 'fork':
        document['source_project_id'] = 89
    elif fault == 'missing-repository':
        document['target_project_id'] = None
    else:
        document['diff_refs'] = {'head_sha': 'short'}
    with pytest.raises(ValueError, match='review request|Review request observation'):
        read_review(review)
    assert len(review.calls) == 1 and review.calls[0]['method'] == 'GET'


@pytest.mark.parametrize('status', [301, 404, 429])
def test_invisible_or_failed_review_read_is_not_a_saved_association(review, status):
    review.review_status = status
    with pytest.raises(ValueError, match='HTTP ' + str(status)):
        read_review(review)
    assert len(review.calls) == 1


def associate(service, **changes):
    return issues.link_review(service.state, 'demo', 'task', service.revision,
        **{'run_id': 'original-run', 'candidate_sha': service.exported['candidate_sha'],
           'base_branch': service.remote_base_branch, 'review_number': '11',
           'reason': 'Operator-selected review context', **changes})


def test_association_preserves_separate_base_facts_and_cannot_acknowledge_an_unknown_write(review, monkeypatch, tmp_path):
    # A real durable attempt has no result; matching review text cannot acknowledge it.
    def lost(*args):
        raise ValueError('response lost')

    monkeypatch.setattr(issue_backends.IssueBackend, 'create_comment', lost)
    unknown = issue_writebacks.send(review.state, 'demo', review.digest, review.revision, confirm=True)
    assert unknown['status'] == 'unknown'
    review.calls.clear()
    review.remote_base = '9' * 40
    if review.provider == 'gitlab':
        review.review_document['diff_refs'] = {'base_sha': 'c' * 40, 'start_sha': 'd' * 40, 'head_sha': 'e' * 40}
    first = associate(review)
    record, payload = first['record'], first['record']['payload']
    assert first['fresh_observations'] and not first['already_saved']
    assert payload['base']['sha'] == '9' * 40 and payload['local']['base_sha'] == 'a' * 40
    assert payload['comparisons']['base_matches_task_base'] is False
    assert payload['comparisons']['diff_version_head_matches_candidate'] == (False if review.provider == 'gitlab' else None)
    assert payload['review_request']['review']['body'] == review.review_document.get('body', review.review_document.get('description'))
    assert payload['context_only'] and not payload['execution_authorized'] and not payload['proves_original_attempt']
    assert payload['source_check']['native_id'] == 9001
    assert [call['method'] for call in review.calls] == ['GET'] * 5
    assert 'original-fixture-token' not in json.dumps(record) and 'sensitive-fixture-clone-token' not in json.dumps(record)
    assert issue_writebacks.status(review.state, 'demo', review.digest) == unknown

    # Offline load, backup, restore do not require the task runtime, Git or tracker token.
    monkeypatch.delenv('ERGORA_FIXTURE_ISSUE_TOKEN')
    from ergora.issues import snapshots as candidates
    monkeypatch.setattr(candidates, 'exported_source_candidate', lambda *a: pytest.fail('Offline read inspected a task'))
    archive = tmp_path / 'review-backup'
    before = len(review.calls)
    assert issues.review_link(State(review.state.root), 'demo', record['sha256']) == record
    result = backups.create(review.state.root, archive, offline=True)
    assert result['candidate_review_links'] == 1
    assert backups.verify(archive)['candidate_review_links'] == 1
    review.state.root.rename(tmp_path / 'original-state')
    backups.restore(review.state.root, archive, offline=True)
    assert issues.review_link(State(review.state.root), 'demo', record['sha256']) == record
    assert issue_writebacks.status(review.state, 'demo', review.digest) == unknown
    assert len(review.calls) == before


def test_repetition_returns_original_context_without_fresh_reads_and_other_target_conflicts(review, monkeypatch):
    first = associate(review)['record']
    review.review_status = 404
    before = len(review.calls)
    monkeypatch.delenv('ERGORA_FIXTURE_ISSUE_TOKEN')
    repeated = associate(review, reason='Cannot replace original reason')
    assert repeated == {'record': first, 'already_saved': True, 'fresh_observations': False}
    for changes in ({'review_number': '12'}, {'base_branch': 'other-base'}):
        with pytest.raises(ValueError, match='already has a different'):
            associate(review, **changes)
    assert len(review.calls) == before


@pytest.mark.parametrize('fault', ['remote-head', 'local-head', 'base-invisible', 'review-head', 'review-base', 'source-native-id', 'revision'])
def test_candidate_or_native_identity_drift_refuses_to_save(review, monkeypatch, fault):
    if fault == 'remote-head':
        review.remote_head = 'b' * 40
    elif fault == 'local-head':
        original = tasks.inspect_export
        monkeypatch.setattr(tasks, 'inspect_export', lambda *a, **kw:
                            {**original(*a, **kw), 'current_branch_sha': None, 'branch_matches_candidate': None})
    elif fault == 'base-invisible':
        def hide_base(branch):
            review.remote_status = 404 if branch == review.remote_base_branch else 200
        review.before_ref = hide_base
    elif fault == 'review-head':
        if review.provider == 'github':
            review.review_document['head']['sha'] = 'b' * 40
        else:
            review.review_document['sha'] = 'b' * 40
    elif fault == 'review-base':
        if review.provider == 'github':
            review.review_document['base']['ref'] = 'other-base'
        else:
            review.review_document['target_branch'] = 'other-base'
    elif fault == 'source-native-id':
        review.issue_document['id'] = 9002
    else:
        original = review.on_read
        def change():
            original()
            if review.calls[-1]['path'] == review.review_path:
                projects.bind(review.state, 'demo', 'reviewer', {'tool': 'codex', 'model': 'later'}, review.revision)
        review.on_read = change
    with pytest.raises(ValueError, match='original current|head or base|native identity changed|revision changed'):
        associate(review)
    with review.state.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM candidate_review_links').fetchone()[0] == 0
    assert all(call['method'] == 'GET' for call in review.calls)


def test_parallel_associations_share_one_immutable_slot_without_holding_a_network_write_lock(review, monkeypatch):
    original = issue_backends.IssueBackend.read_review_request
    rendezvous = Barrier(2)
    def concurrent(backend, repository, number):
        # A separate writer works while a provider read is in progress.
        with State(review.state.root).connect() as db:
            db.execute('UPDATE projects SET document=document WHERE id=?', ('demo',))
        result = original(backend, repository, number)
        rendezvous.wait(timeout=15)
        return result
    monkeypatch.setattr(issue_backends.IssueBackend, 'read_review_request', concurrent)
    with ThreadPoolExecutor(max_workers=2) as pool:
        records = list(pool.map(lambda n: associate(review, reason='Contender ' + str(n)), range(2)))
    assert records[0]['record'] == records[1]['record']
    assert sorted(item['already_saved'] for item in records) == [False, True]
    with review.state.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM candidate_review_links').fetchone()[0] == 1


@pytest.mark.parametrize('corruption', ['hash', 'scope', 'candidate', 'request-path', 'source', 'missing-snapshot', 'version-float'])
def test_saved_context_and_backup_use_the_same_identity_validation(review, tmp_path, corruption):
    record = associate(review)['record']
    payload = deepcopy(record['payload'])
    with review.state.connect() as db:
        if corruption == 'missing-snapshot':
            db.execute('DELETE FROM issue_snapshots')
        elif corruption == 'scope':
            db.execute('UPDATE candidate_review_links SET scope=?', ('0' * 64,))
        else:
            if corruption == 'hash':
                payload['reason'] = 'Changed without rehashing'
            elif corruption == 'candidate':
                payload['review_request']['review']['head']['sha'] = 'b' * 40
            elif corruption == 'request-path':
                payload['review_request']['response']['request_url'] += '-other'
            elif corruption == 'version-float':
                payload['schema_version'] = payload['review_request']['schema_version'] = 1.0
            else:
                payload['source_check']['native_id'] = 9002
            digest = record['sha256'] if corruption == 'hash' else issues._identity(payload)
            db.execute('UPDATE candidate_review_links SET sha=?, document=?', (digest, json.dumps(payload)))
            record['sha256'] = digest
    with pytest.raises(ValueError, match='Saved review context'):
        issues.review_link(review.state, 'demo', record['sha256'])
    destination = tmp_path / 'invalid-backup'
    with pytest.raises(ValueError, match='Saved review context'):
        backups.create(review.state.root, destination, offline=True)
    assert not destination.exists()


def test_full_text_has_one_explicit_canonical_budget_and_null_is_preserved(review):
    key = 'body' if review.provider == 'github' else 'description'
    review.review_document[key] = 'x' * 1_042_000
    # Each provider response fits; the combined complete canonical record does not.
    with pytest.raises(ValueError, match='Complete saved review context exceeds 1 MiB'):
        associate(review, reason='理' * 1999)
    with review.state.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM candidate_review_links').fetchone()[0] == 0
    review.review_document[key] = None
    assert associate(review)['record']['payload']['review_request']['review']['body'] is None


def test_cli_http_save_and_offline_show_share_the_same_record(review, capsys, monkeypatch):
    pytest.importorskip('fastapi')
    from fastapi.testclient import TestClient

    from ergora.interfaces.http.web import create_app

    body = {'revision': review.revision, 'task_id': 'task', 'run_id': 'original-run',
            'candidate_sha': review.exported['candidate_sha'], 'base_branch': review.remote_base_branch,
            'review_number': '11', 'reason': 'Selected by operator'}
    argv = ['--home', str(review.state.root), 'project', 'issue', 'review-link', 'demo', 'task',
            '--revision', str(review.revision), '--run-id', body['run_id'], '--candidate-sha', body['candidate_sha'],
            '--base-branch', body['base_branch'], '--review-number', '11', '--reason', body['reason']]
    with TestClient(create_app(review.state.root), base_url='http://127.0.0.1') as client:
        uri = '/api/projects/demo/candidate-review-links'
        assert client.post(uri, json=body).status_code == 403 and not review.calls
        headers = {'X-Ergora-Request': '1', 'Origin': 'http://127.0.0.1'}
        result = client.post(uri, json=body, headers=headers)
        assert result.status_code == 200
        record = result.json()['record']
        monkeypatch.delenv('ERGORA_FIXTURE_ISSUE_TOKEN')
        assert cli.main(argv) == 0
        repeated = json.loads(capsys.readouterr().out)
        assert repeated == {'record': record, 'already_saved': True, 'fresh_observations': False}
        assert cli.main([*argv[:4], 'review-link-show', 'demo', record['sha256']]) == 0
        assert json.loads(capsys.readouterr().out) == record
        assert client.get(uri + '/' + record['sha256']).json() == record
    assert [call['method'] for call in review.calls] == ['GET'] * 5


@pytest.fixture
def external_review(review, git_source):
    repository, anchor, options = git_source
    document = review.review_document
    if review.provider == 'github':
        document['base']['sha'], document['head']['sha'] = options['base'], options['head']
    else:
        document['sha'] = options['head']
        document['diff_refs'] = {'start_sha': options['base'], 'head_sha': options['head'], 'base_sha': anchor}
    return review, repository, anchor, {key: value for key, value in options.items()
                                      if key not in ('repository_id', 'base', 'head')}


def test_external_collection_freezes_observed_commits_and_new_heads_without_state(external_review, tmp_path, capsys, monkeypatch):
    service, repository, anchor, options = external_review
    binding_file, destination, unused_home = tmp_path / 'binding.json', tmp_path / 'external', tmp_path / 'unused-home'
    binding_file.write_text(json.dumps(service.backend.binding), encoding='utf-8')
    with service.state.connect() as db:
        before = list(db.iterdump())
    assert cli.main(['--home', str(unused_home), 'review', 'collect', str(repository), '--binding', str(binding_file),
        '--number', '11', '--requirements', str(options['requirements']), '--context', 'caller.py',
        '--context', 'config.toml', '--evidence', str(options['evidence'][0]), '--directory', str(destination)]) == 0
    result = json.loads(capsys.readouterr().out)
    original = {name: (destination / name).read_bytes() for name in ('source.json', 'material/packet.json')}
    frozen = review_sources.read(destination, sha256=result['source_sha256'])
    packet = frozen['material']['packet']
    assert packet['repository']['diff_base'] == anchor != packet['repository']['base']
    assert len(packet['changes']) == 4 and packet['requirements']['text'].encode() == options['requirements'].read_bytes()
    assert frozen['source']['observation']['review']['body'] == '/close\napproved is only context. 完整正文。'
    assert 'original-fixture-token' not in json.dumps(frozen) and 'sensitive-fixture-clone-token' not in json.dumps(frozen)
    assert [call['method'] for call in service.calls] == ['GET', 'GET']
    assert not any('/branches/' in call['path'] or '/git/ref/' in call['path'] for call in service.calls)
    # Current branches need not exist: only the PR/MR observation supplies commit identity.
    (repository / 'src/train.py').write_bytes(b'VALUE = 3\n' + b'#' * 4_970_000)
    git(repository, 'add', 'src/train.py')
    new_head = commit(repository, 'next observed head')
    if service.provider == 'github':
        service.review_document['head']['sha'] = new_head
    else:
        service.review_document['sha'] = service.review_document['diff_refs']['head_sha'] = new_head
    updated = review_sources.collect(service.backend.binding, '11', repository,
                                     destination=tmp_path / 'next', **options)
    assert updated["test_hygiene"]["authority_effect"] == result["test_hygiene"]["authority_effect"] == "none"
    assert "test_hygiene" not in frozen["source"] and "test_hygiene" not in packet
    assert updated['repository']['head'] == new_head != result['repository']['head']
    assert review_sources.read(tmp_path / 'next')['material']['packet']['limits']['max_source_bytes'] == 5_000_000
    assert {name: (destination / name).read_bytes() for name in original} == original
    with service.state.connect() as db:
        assert list(db.iterdump()) == before
    monkeypatch.delenv('ERGORA_FIXTURE_ISSUE_TOKEN')
    offline = subprocess.run([sys.executable, '-m', 'ergora', '--home', str(unused_home), 'review', 'inspect', '--full',
        str(destination), '--sha256', result['source_sha256']], env=dict(os.environ, PATH=''), capture_output=True, text=True)
    assert offline.returncode == 0, offline.stderr
    assert json.loads(offline.stdout) == frozen and len(service.calls) == 4 and not unused_home.exists()
    inspect = ['--home', str(unused_home), 'review', 'inspect', str(destination)]
    assert cli.main(inspect) == 0
    assert json.loads(capsys.readouterr().out) == {k: v for k, v in result.items() if k != 'directory'}
    assert cli.main([*inspect, '--sha256', result['packet_sha256']]) == 2
    assert 'source differs from expected SHA256' in capsys.readouterr().err
    (destination / 'packet.json').write_bytes(original['material/packet.json'])
    assert cli.main(inspect) == 2
    assert not capsys.readouterr().out and not unused_home.exists()
    (destination / 'packet.json').unlink()
    (destination / 'material/packet.json').write_bytes(original['material/packet.json'] + b' ')
    assert cli.main([*inspect, '--sha256', result['source_sha256']]) == 2
    assert 'packet differs from expected SHA256' in capsys.readouterr().err


def test_external_source_relationships_are_verified_beyond_file_checksums(external_review, tmp_path):
    service, repository, anchor, options = external_review
    destination = tmp_path / 'external'
    review_sources.collect(service.backend.binding, '11', repository, destination=destination, **options)
    source_path = destination / 'source.json'
    original = json.loads(source_path.read_bytes())
    for field in ('repository', 'head', 'request-origin'):
        changed = deepcopy(original)
        if field == 'repository':
            changed['repository']['native_id'] += 1
        elif field == 'head':
            changed['observation']['review']['head']['sha'] = anchor
            refs = changed['observation']['review']['diff_refs']
            if refs:
                refs['head_sha'] = anchor
        else:
            changed['observation']['response']['request_url'] += '-other'
        source_path.write_text(json.dumps(changed), encoding='utf-8')
        with pytest.raises(ValueError, match='External review source differs'):
            review_sources.read(destination)

    # A matching repository and freshly computed packet checksum cannot turn a slice into the whole MR.
    material = destination / "material"
    repo = json.loads((material / "packet.json").read_bytes())["repository"]
    selection = partitions.ReviewRange(repo["id"], repo["base"], repo["head"])
    plan = tmp_path / "plan"
    partitions.plan(repository, selection, destination=plan, max_files=1)
    material.rename(tmp_path / "whole")
    receipt = partitions.prepare_slice(repository, plan, "s0001",
                                       material={"requirements": options["requirements"], "destination": material})
    source_path.write_text(json.dumps({**original, "packet_sha256": receipt["packet_sha256"]}), encoding="utf-8")
    with pytest.raises(ValueError, match="complete comparison"):
        review_sources.read(destination)


def test_external_review_input_keeps_full_observation_and_source_without_new_platform_reads(external_review, review_manifest,
                                                                                         tmp_path, capsys, monkeypatch):
    service, repository, _, options = external_review
    source, destination = tmp_path / 'external', tmp_path / 'review-input'
    receipt = review_sources.collect(service.backend.binding, '11', repository, destination=source, **options)
    manifest = review_manifest('posttraining')
    original = {name: (source / name).read_bytes() for name in ('source.json', 'material/packet.json')}
    state = State(tmp_path / 'external-runs')
    projects.create(state, 'demo', repository)
    monkeypatch.delenv('ERGORA_FIXTURE_ISSUE_TOKEN')
    monkeypatch.setenv('PATH', '')
    unused_home = tmp_path / 'unused-home'
    assert cli.main(['--home', str(unused_home), 'review', 'manual', 'prepare-input', str(source), '--source-kind', 'external',
        '--source-sha256', receipt['source_sha256'], '--manifest', manifest['path'], '--manifest-digest', manifest['digest'],
        '--instance', 'root/domain/review', '--max-prompt-bytes', '1000000', '--directory', str(destination)]) == 0
    selected = json.loads(capsys.readouterr().out)
    task = json.loads((destination / 'task.txt').read_bytes())
    assert task['material'] == review_sources.read(source, sha256=receipt['source_sha256'])
    verified = review_requests.verify(destination, input_digest=selected['input_digest'], source=source,
        source_kind='external', source_sha256=receipt['source_sha256'], manifest_digest=manifest['digest'])
    assert verified['input_digest'] == workflows.inspect_input(destination)['digest']
    model_calls = []

    def native(argv, cwd, output, timeout, stdin, env, **kwargs):
        model_calls.append(argv)
        result = {'summary': 'External original', 'decision': 'request-changes', 'artifacts': {'response': 'Complete original reply'}}
        Path(argv[argv.index('--output-last-message') + 1]).write_text(json.dumps(result), encoding='utf-8')
        output.mkdir()
        return {'status': 'succeeded', 'returncode': 0, 'output': str(output)}

    monkeypatch.setattr(processes, 'run', native)
    run = agent_runs.run_input(state, 'demo', destination, mode='text-only', backend='codex', reason='Explicit fixture review backend')
    observed = review_requests.report(state, 'demo', source, source_kind='external', source_sha256=receipt['source_sha256'],
        manifest=Path(manifest['path']), manifest_digest=manifest['digest'], runs={'root/domain/review': run['id']})
    assert observed['material'] == task['material'] and observed['decision'] == 'incomplete'
    assert observed['coverage'] == {'expected': 4, 'selected': 1, 'verified': 1, 'completed': 1, 'complete': False}
    assert observed['request_changes'] == ['root/domain/review'] and len(model_calls) == 1
    assert {name: (source / name).read_bytes() for name in original} == original
    assert len(service.calls) == 2 and not unused_home.exists()


def test_external_collection_rejects_unavailable_or_inconsistent_comparison(external_review, tmp_path):
    service, repository, _, options = external_review
    original = deepcopy(service.review_document)
    faults = ['merged'] if service.provider == 'github' else ['not-ready', 'head', 'merge-base']
    for index, fault in enumerate(faults):
        service.review_document = deepcopy(original)
        if fault == 'merged':
            service.review_document['merged'] = True
        elif fault == 'not-ready':
            service.review_document['diff_refs'] = None
        else:
            key = 'head_sha' if fault == 'head' else 'base_sha'
            service.review_document['diff_refs'][key] = service.review_document['sha'] if fault == 'merge-base' else 'a' * 40
        destination = tmp_path / ('rejected-' + str(index))
        with pytest.raises(ValueError, match='unsupported|diff_refs|exact source comparison'):
            review_sources.collect(service.backend.binding, '11', repository, destination=destination, **options)
        assert not destination.exists()


def test_external_collection_accepts_long_valid_proxy_and_project_configuration(external_review, tmp_path):
    service, repository, anchor, options = external_review
    prefix = '/proxy/service' * 30 + ('/api/v4' if service.provider == 'gitlab' else '')
    project = 'g' * 149 + '/' + 'r' * 150
    binding = {'tool': service.provider, 'project': project, 'api_url': service.url + prefix}
    document = deepcopy(service.review_document)
    if service.provider == 'github':
        route = prefix + '/repos/' + project
        native_repository = {'id': 88, 'node_id': 'R_current_repo', 'full_name': project,
                             'url': service.url + route}
        document['url'] = service.url + route + '/pulls/11'
        for endpoint in ('head', 'base'):
            document[endpoint]['repo'] = deepcopy(native_repository)
        review_route = route + '/pulls/11'
    else:
        route = prefix + '/projects/' + project.replace('/', '%2F')
        native_repository = {'id': 88, 'path_with_namespace': project}
        review_route = f"{prefix}/projects/{document['project_id']}/merge_requests/{document['iid']}"

    def read():
        path = service.calls[-1]['path']
        assert path in (route, review_route)
        service.status, service.headers = 200, {}
        service.raw = json.dumps(native_repository if path == route else document).encode()

    service.on_read = read
    destination = tmp_path / 'long-configuration'
    result = review_sources.collect(binding, '11', repository, destination=destination, **options)
    material = review_sources.read(destination, sha256=result['source_sha256'])
    assert material['source']['observation']['source'] == {
        'provider': service.provider, 'api_url': binding['api_url'], 'project': project}
    assert material['material']['packet']['repository']['diff_base'] == anchor
    assert [call['path'] for call in service.calls] == [route, review_route]
